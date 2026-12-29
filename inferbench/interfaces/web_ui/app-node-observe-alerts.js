"use strict";
// Unified threshold-based health/color semantics and aggregated alert helpers
// shared across compute nodes, inference services, topology, and observability.

const IB_THRESHOLDS = {
  hbmWarn: 85,
  hbmCritical: 92,
  ramWarn: 85,
  ramCritical: 95,
  kvWarn: 80,
  kvCriticalQueue: 92,
  kvCriticalRaw: 95,
  tempWarn: 80,
  tempCritical: 88,
  skewWarnMs: 50,
  skewCriticalMs: 100,
  heartbeatWarnSec: 45,
  heartbeatCriticalSec: 90,
  queueWarn: 1,
  queueCritical: 16,
};

const _IB_SEVERITY_RANK = { neutral: 0, ok: 1, warn: 2, danger: 3 };

function _ibFinite(v) {
  if (v === null || v === undefined || typeof v === "boolean" || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function _ibMaxTone(a, b) {
  const ra = _IB_SEVERITY_RANK[a] ?? 0;
  const rb = _IB_SEVERITY_RANK[b] ?? 0;
  return rb > ra ? b : a;
}

function ibToneClass(tone) {
  if (tone === "danger") return "is-danger";
  if (tone === "warn") return "is-warn";
  if (tone === "ok") return "is-ok";
  return "";
}

/**
 * Resolve effective memory occupancy for warning/critical coloring.
 * - When static reservation or baseline context exists (#95), judge live growth
 *   above the reserved floor (still escalating near-OOM raw >= 98% with growth).
 * - When no reservation context exists (idle/standard nodes, per-card metrics),
 *   fall back to raw occupancy so warning (>=85%) and critical (>=92%) colors
 *   are never silently lost.
 */
function ibResolveMemoryPressure(rawPct, livePct, baselinePct, staticReservedPct) {
  const raw = _ibFinite(rawPct);
  const live = _ibFinite(livePct);
  const base = _ibFinite(baselinePct);
  const stat = _ibFinite(staticReservedPct);
  const hasCtx = base !== null || stat !== null;
  if (!hasCtx) {
    return { effectivePct: raw !== null ? raw : live, mode: "raw", floorPct: 0 };
  }
  const floor = Math.min(100, Math.max(0, base !== null ? base : 0, stat !== null ? stat : 0));
  let eff = live;
  if (eff === null && raw !== null) {
    const headroom = Math.max(0, 100 - floor);
    const growth = Math.max(0, raw - floor);
    eff = headroom <= 0 ? (growth > 0 ? 100 : 0) : (growth / headroom) * 100;
  }
  if (raw !== null && raw >= 98 && raw > floor + 0.5) {
    eff = eff !== null ? Math.max(eff, raw) : raw;
  }
  return { effectivePct: eff, mode: "live", floorPct: floor };
}

function ibMetricTone(kind, value, ctx) {
  const c = ctx && typeof ctx === "object" ? ctx : {};
  const v = _ibFinite(value);
  if (kind === "hbm") {
    const mem = ibResolveMemoryPressure(v, c.livePct, c.baselinePct, c.staticReservedPct);
    if (mem.effectivePct === null) return "neutral";
    if (mem.effectivePct >= IB_THRESHOLDS.hbmCritical) return "danger";
    if (mem.effectivePct >= IB_THRESHOLDS.hbmWarn) return "warn";
    return "ok";
  }
  if (kind === "ram") {
    const mem = ibResolveMemoryPressure(v, c.livePct, c.baselinePct, c.staticReservedPct);
    if (mem.effectivePct === null) return "neutral";
    if (mem.effectivePct >= IB_THRESHOLDS.ramCritical) return "danger";
    if (mem.effectivePct >= IB_THRESHOLDS.ramWarn) return "warn";
    return "ok";
  }
  if (kind === "kv") {
    if (v === null) return "neutral";
    const q = _ibFinite(c.queueDepth);
    const hasQueue = q !== null && q > 0;
    if ((hasQueue && v >= IB_THRESHOLDS.kvCriticalQueue) || v >= IB_THRESHOLDS.kvCriticalRaw) return "danger";
    if (v >= IB_THRESHOLDS.kvWarn) return "warn";
    return "ok";
  }
  if (kind === "temp") {
    if (v === null) return "neutral";
    if (v >= IB_THRESHOLDS.tempCritical) return "danger";
    if (v >= IB_THRESHOLDS.tempWarn) return "warn";
    return "ok";
  }
  if (kind === "skew") {
    if (v === null) return "neutral";
    const abs = Math.abs(v);
    if (abs > IB_THRESHOLDS.skewCriticalMs) return "danger";
    if (abs > IB_THRESHOLDS.skewWarnMs) return "warn";
    return "ok";
  }
  if (kind === "heartbeat") {
    if (v === null) return "neutral";
    if (v > IB_THRESHOLDS.heartbeatCriticalSec) return "danger";
    if (v > IB_THRESHOLDS.heartbeatWarnSec) return "warn";
    return "ok";
  }
  if (kind === "queue") {
    if (v === null) return "neutral";
    if (v >= IB_THRESHOLDS.queueCritical) return "danger";
    if (v >= IB_THRESHOLDS.queueWarn) return "warn";
    return "ok";
  }
  if (kind === "retracted") {
    if (v === null) return "neutral";
    return v > 0 ? "danger" : "ok";
  }
  return "neutral";
}

function ibHeartbeatAgeSec(isoOrMs) {
  if (!isoOrMs) return null;
  const ms = typeof isoOrMs === "number" ? isoOrMs : Date.parse(String(isoOrMs));
  if (!Number.isFinite(ms)) return null;
  return Math.max(0, (Date.now() - ms) / 1000);
}

function ibEvaluateNodeHealth(node) {
  if (!node || typeof node !== "object") {
    return { level: "neutral", reasons: [], metrics: {}, alertCount: 0 };
  }
  const st = String(node.status || "unknown").toLowerCase();
  const s = node.telemetry_summary && typeof node.telemetry_summary === "object" ? node.telemetry_summary : null;
  const reasons = [];
  let level = st === "online" ? "ok" : "neutral";
  if (st === "offline" || st === "down" || st === "unhealthy" || st === "failed") {
    level = "danger";
    reasons.push("节点离线");
  } else if (st === "degraded" || st === "stale") {
    level = _ibMaxTone(level, "warn");
    reasons.push("节点降级");
  }
  const skewTone = ibMetricTone("skew", node.clock_skew_ms);
  if (skewTone === "danger") {
    level = "danger";
    reasons.push("时钟漂移超限 (" + Math.round(Math.abs(Number(node.clock_skew_ms))) + "ms)");
  } else if (skewTone === "warn") {
    level = _ibMaxTone(level, "warn");
    reasons.push("时钟漂移偏高 (" + Math.round(Math.abs(Number(node.clock_skew_ms))) + "ms)");
  }
  const hbAge = st === "online" ? ibHeartbeatAgeSec(node.last_seen_at) : null;
  const hbTone = hbAge !== null ? ibMetricTone("heartbeat", hbAge) : "neutral";
  if (hbTone === "danger") {
    level = "danger";
    reasons.push("心跳超时 (" + Math.round(hbAge) + "s)");
  } else if (hbTone === "warn") {
    level = _ibMaxTone(level, "warn");
    reasons.push("心跳延迟 (" + Math.round(hbAge) + "s)");
  }

  let hbmTone = "neutral", tempTone = "neutral", kvTone = "neutral", ramTone = "neutral", queueTone = "neutral";
  let alertCount = 0;
  if (s) {
    alertCount = Number(s.alert_count || 0);
    const hl = String(s.health_level || "").toLowerCase();
    if (hl === "critical") {
      level = "danger";
      reasons.push("存在危急告警");
    } else if (hl === "warn" || hl === "warning") {
      level = _ibMaxTone(level, "warn");
      reasons.push("存在预警事件");
    }
    if (s.hw_health_ok === false) {
      level = "danger";
      reasons.push("加速卡硬件异常");
    }
    const cSt = String(s.collector_status || "").toLowerCase();
    if (cSt && cSt !== "ok") {
      const cDanger = cSt === "error" || cSt === "unavailable";
      level = _ibMaxTone(level, cDanger ? "danger" : "warn");
      reasons.push("采集器" + (cDanger ? "异常" : "降级"));
    }
    hbmTone = ibMetricTone("hbm", s.hbm_peak_pct, {
      livePct: s.hbm_live_pct,
      baselinePct: s.hbm_baseline_pct,
      staticReservedPct: s.hbm_static_reserved_pct,
    });
    if (hbmTone === "danger") {
      level = "danger";
      reasons.push("HBM 告警 (" + Number(s.hbm_peak_pct).toFixed(1) + "%)");
    } else if (hbmTone === "warn") {
      level = _ibMaxTone(level, "warn");
      reasons.push("HBM 预警 (" + Number(s.hbm_peak_pct).toFixed(1) + "%)");
    }
    tempTone = ibMetricTone("temp", s.card_temp_max_c);
    if (tempTone === "danger") {
      level = "danger";
      reasons.push("温度过高 (" + Math.round(Number(s.card_temp_max_c)) + "°C)");
    } else if (tempTone === "warn") {
      level = _ibMaxTone(level, "warn");
      reasons.push("温度偏高 (" + Math.round(Number(s.card_temp_max_c)) + "°C)");
    }
    kvTone = ibMetricTone("kv", s.engine_kv_cache_usage_pct, { queueDepth: s.engine_queue_depth });
    if (kvTone === "danger") {
      level = "danger";
      reasons.push("KV 饱和 (" + Math.round(Number(s.engine_kv_cache_usage_pct)) + "%)");
    } else if (kvTone === "warn") {
      level = _ibMaxTone(level, "warn");
      reasons.push("KV 偏高 (" + Math.round(Number(s.engine_kv_cache_usage_pct)) + "%)");
    }
    ramTone = ibMetricTone("ram", s.host_ram_pct, {
      livePct: s.ram_live_pct,
      baselinePct: s.ram_baseline_pct,
      staticReservedPct: s.ram_static_reserved_pct,
    });
    if (ramTone === "danger") {
      level = "danger";
      reasons.push("主机内存告警 (" + Math.round(Number(s.host_ram_pct)) + "%)");
    } else if (ramTone === "warn") {
      level = _ibMaxTone(level, "warn");
      reasons.push("主机内存预警 (" + Math.round(Number(s.host_ram_pct)) + "%)");
    }
    queueTone = ibMetricTone("queue", s.engine_queue_depth);
    if (queueTone === "danger") {
      level = "danger";
      reasons.push("请求严重排队 (" + Math.round(Number(s.engine_queue_depth)) + ")");
    } else if (queueTone === "warn") {
      level = _ibMaxTone(level, "warn");
      reasons.push("请求排队 (" + Math.round(Number(s.engine_queue_depth)) + ")");
    }
  }
  return {
    level,
    reasons: Array.from(new Set(reasons)),
    alertCount,
    metrics: { hbmTone, tempTone, kvTone, ramTone, skewTone, hbTone, queueTone },
  };
}

function ibEvaluateServiceHealth(svc, nodesList) {
  if (!svc || typeof svc !== "object") {
    return { level: "neutral", reasons: [], summary: {} };
  }
  const st = String(svc.status || "unknown").toLowerCase();
  if (st === "archived") return { level: "archived", reasons: ["服务已归档"], summary: {} };
  const reasons = [];
  let level = (st === "active" || st === "healthy" || st === "online") ? "ok" : "neutral";
  if (st === "offline" || st === "unhealthy" || st === "failed" || st === "error") {
    level = "danger";
    reasons.push("服务" + (st === "offline" ? "离线" : "异常"));
  } else if (st === "stale" || st === "degraded") {
    level = _ibMaxTone(level, "warn");
    reasons.push(st === "stale" ? "拓扑已过期" : "服务降级");
  }

  const members = Array.isArray(svc.members) ? svc.members : [];
  const memberIds = Array.from(new Set(
    (Array.isArray(svc.member_node_ids) && svc.member_node_ids.length
      ? svc.member_node_ids
      : members.map((m) => m && m.node_id))
      .map((x) => String(x || "").trim())
      .filter(Boolean)
  ));
  const statusMap = svc.member_node_status && typeof svc.member_node_status === "object" ? svc.member_node_status : {};
  const pool = Array.isArray(nodesList)
    ? nodesList
    : (typeof state !== "undefined" && state && Array.isArray(state.nodes) ? state.nodes : []);
  const byId = new Map(pool.map((n) => [String(n.node_id || ""), n]));

  let hbmPeak = null, tempMax = null, kvMax = null;
  let hbmTone = "neutral", tempTone = "neutral", kvTone = "neutral";
  let offlineMembers = 0, alertCount = 0;

  memberIds.forEach((nid) => {
    const node = byId.get(nid);
    const ms = String(statusMap[nid] || (node && node.status) || "").toLowerCase();
    if (ms === "offline" || ms === "missing" || ms === "down") {
      offlineMembers += 1;
      level = "danger";
      reasons.push("节点 " + nid + " 离线");
    } else if (ms === "degraded") {
      level = _ibMaxTone(level, "warn");
      reasons.push("节点 " + nid + " 降级");
    }
    if (node) {
      const nh = ibEvaluateNodeHealth(node);
      alertCount += nh.alertCount || 0;
      if (nh.level === "danger") {
        level = "danger";
        if (nh.reasons.length) reasons.push(nid + "：" + nh.reasons[0]);
      } else if (nh.level === "warn") {
        level = _ibMaxTone(level, "warn");
        if (nh.reasons.length) reasons.push(nid + "：" + nh.reasons[0]);
      }
      const s = node.telemetry_summary && typeof node.telemetry_summary === "object" ? node.telemetry_summary : null;
      if (s) {
        const hv = _ibFinite(s.hbm_peak_pct);
        if (hv !== null && (hbmPeak === null || hv > hbmPeak)) hbmPeak = hv;
        const tv = _ibFinite(s.card_temp_max_c);
        if (tv !== null && (tempMax === null || tv > tempMax)) tempMax = tv;
        const kv = _ibFinite(s.engine_kv_cache_usage_pct);
        if (kv !== null && (kvMax === null || kv > kvMax)) kvMax = kv;
        hbmTone = _ibMaxTone(hbmTone, nh.metrics.hbmTone || "neutral");
        tempTone = _ibMaxTone(tempTone, nh.metrics.tempTone || "neutral");
        kvTone = _ibMaxTone(kvTone, nh.metrics.kvTone || "neutral");
      }
    }
  });

  return {
    level,
    reasons: Array.from(new Set(reasons)),
    summary: { hbmPeak, hbmTone, tempMax, tempTone, kvMax, kvTone, offlineMembers, alertCount },
  };
}

function ibEvaluateTopoInstanceHealth(inst, nodesList) {
  if (!inst || typeof inst !== "object") {
    return { level: "neutral", dotCls: "is-idle", badgeTone: "neutral", reasons: [], nodeHealth: null, summary: null };
  }
  const hs = String(inst.health_status || "unknown").toLowerCase();
  const life = String(inst.lifecycle_state || "").toLowerCase();
  const fresh = String(inst.freshness || "").toLowerCase();
  const reasons = [];
  let level = "neutral";
  if (hs === "unhealthy" || hs === "offline" || hs === "failed" || hs === "critical" || hs === "error") {
    level = "danger";
    reasons.push("实例健康异常 (" + hs + ")");
  } else if (hs === "degraded" || hs === "warn" || hs === "warning") {
    level = "warn";
    reasons.push("实例状态降级");
  } else if (hs === "healthy" || hs === "ok" || hs === "online" || hs === "active") {
    level = "ok";
  }
  if (life === "stale" || fresh === "stale") {
    level = _ibMaxTone(level, "warn");
    reasons.push("拓扑探测已过期");
  } else if (fresh === "aging") {
    level = _ibMaxTone(level, "warn");
    reasons.push("拓扑探测老化");
  }

  const pool = Array.isArray(nodesList)
    ? nodesList
    : (typeof state !== "undefined" && state && Array.isArray(state.nodes) ? state.nodes : []);
  const node = pool.find((n) => String(n.node_id || "") === String(inst.node_id || "")) || null;
  let nodeHealth = null;
  let summary = null;
  if (node) {
    nodeHealth = ibEvaluateNodeHealth(node);
    summary = node.telemetry_summary && typeof node.telemetry_summary === "object" ? node.telemetry_summary : null;
    if (nodeHealth.level === "danger") {
      level = "danger";
      nodeHealth.reasons.slice(0, 2).forEach((r) => reasons.push("宿主 " + r));
    } else if (nodeHealth.level === "warn") {
      level = _ibMaxTone(level, "warn");
      nodeHealth.reasons.slice(0, 2).forEach((r) => reasons.push("宿主 " + r));
    } else if (level === "neutral" && nodeHealth.level === "ok") {
      level = "ok";
    }
  }
  const dotCls = level === "danger" ? "is-danger" : (level === "warn" ? "is-warn" : (level === "ok" ? "is-ok" : "is-idle"));
  const badgeTone = level === "danger" ? "failed" : (level === "warn" ? "draft" : (level === "ok" ? "completed" : "neutral"));
  return {
    level,
    dotCls,
    badgeTone,
    reasons: Array.from(new Set(reasons)),
    nodeHealth,
    summary,
  };
}

function _renderObsAggCard(g) {
  const sevLabel = g.severity === "critical" ? "危急" : (g.severity === "warn" ? "告警" : "信息");
  const latestClock = g.latestTs ? formatClock(new Date(g.latestTs)) : "—";
  const spanTxt = g.latestTs && g.earliestTs && g.latestTs > g.earliestTs
    ? ("持续 " + _formatSpanDuration(g.latestTs - g.earliestTs))
    : "";

  let metricSummary = "";
  if (g.hasNum) {
    if (g.isDelta) {
      const sumSign = g.sumDelta >= 0 ? "+" : "";
      const sumTxt = sumSign + formatNumber(g.sumDelta, g.metricUnit === "%" ? 1 : 0) + g.metricUnit;
      metricSummary = g.count > 1
        ? ("累计 " + sumTxt + (g.latestMetricRaw ? (" · 最近 " + g.latestMetricRaw) : ""))
        : ("本次 " + (g.latestMetricRaw || sumTxt));
    } else {
      const digits = g.metricUnit === "%" ? 1 : 0;
      const latestTxt = g.latestMetric !== null ? (formatNumber(g.latestMetric, digits) + g.metricUnit) : g.latestMetricRaw;
      if (g.count > 1 && g.minVal !== null && g.maxVal !== null) {
        if (Math.abs(g.maxVal - g.minVal) < 0.05) {
          metricSummary = "持续 " + latestTxt;
        } else {
          metricSummary = "最新 " + latestTxt + " · 范围 " + formatNumber(g.minVal, digits) + "–" + formatNumber(g.maxVal, digits) + g.metricUnit;
        }
      } else {
        metricSummary = "当前 " + latestTxt;
      }
    }
  }

  const historyHtml = g.count > 1
    ? '<details class="obs-agg-history"><summary>查看最近 ' + Math.min(5, g.items.length) + ' 次触发</summary><ul>' +
        g.items.slice(0, 5).map((it) => {
          const clk = it.tsMs ? formatClock(new Date(it.tsMs)) : "—";
          return '<li><time>' + esc(clk) + '</time><span>' + esc(it.metricRaw || it.rawTitle) + (it.seqNo !== null && it.seqNo !== undefined ? (' · 阶段 ' + esc(it.seqNo)) : "") + '</span></li>';
        }).join("") +
      '</ul></details>'
    : "";

  return '<article class="obs-event-item obs-event-agg is-' + esc(g.severity) + '">' +
    '<div class="obs-agg-top">' +
      '<span class="obs-sev-pill">' + esc(sevLabel) + '</span>' +
      '<strong class="obs-agg-title" title="' + esc(g.title) + '">' + esc(g.title) + '</strong>' +
      (g.count > 1 ? '<span class="obs-agg-count" title="窗口内共触发 ' + esc(g.count) + ' 次">×' + esc(g.count) + '</span>' : "") +
    '</div>' +
    '<div class="obs-agg-meta">' +
      (metricSummary ? '<span class="obs-agg-metric">' + esc(metricSummary) + '</span>' : "") +
      '<span class="obs-agg-time">最近 ' + esc(latestClock) + (spanTxt ? (" · " + esc(spanTxt)) : "") + '</span>' +
    '</div>' +
    historyHtml +
  '</article>';
}

function _buildLifecycleLedger(lifecycleGroups) {
  const stageMap = new Map();
  const runRows = [];
  lifecycleGroups.forEach((g) => {
    const sm = g.title.match(_OBS_STAGE_LIFECYCLE_RE);
    if (sm) {
      const action = sm[1];
      let rawName = sm[2].trim();
      let verdict = "";
      const vm = rawName.match(/^(.*?)\s*[（(]\s*(PASS|FAIL|WARN|ERROR|SKIPPED|OK)\s*[)）]\s*$/i);
      if (vm) {
        rawName = vm[1].trim();
        verdict = vm[2].toUpperCase();
      }
      if (!stageMap.has(rawName)) {
        stageMap.set(rawName, { name: rawName, started: 0, finished: 0, verdict: "", latestTs: g.latestTs, count: 0 });
      }
      const entry = stageMap.get(rawName);
      entry.count += g.count;
      if (action === "启动" || action === "开始") entry.started += g.count;
      else entry.finished += g.count;
      if (verdict) entry.verdict = verdict;
      else if (action === "失败") entry.verdict = "FAIL";
      else if (action === "跳过") entry.verdict = "SKIPPED";
      if (g.latestTs !== null && (entry.latestTs === null || g.latestTs > entry.latestTs)) entry.latestTs = g.latestTs;
      return;
    }
    runRows.push(g);
  });

  const stageRows = Array.from(stageMap.values()).sort((a, b) => (b.latestTs || 0) - (a.latestTs || 0));
  const passCount = stageRows.filter((r) => r.verdict === "PASS" || r.verdict === "OK").length;
  const failCount = stageRows.filter((r) => r.verdict === "FAIL" || r.verdict === "ERROR").length;
  const totalEvents = lifecycleGroups.reduce((s, g) => s + g.count, 0);

  const summaryBits = [];
  if (stageRows.length) summaryBits.push(stageRows.length + " 阶段");
  if (passCount) summaryBits.push(passCount + " 通过");
  if (failCount) summaryBits.push(failCount + " 异常");
  if (runRows.length) summaryBits.push(runRows.reduce((s, r) => s + r.count, 0) + " 次运行记录");
  if (!summaryBits.length) summaryBits.push(totalEvents + " 条");

  const runHtml = runRows.length
    ? '<div class="obs-lifecycle-runs">' + runRows.map((r) => {
        const clk = r.latestTs ? formatClock(new Date(r.latestTs)) : "—";
        return '<div class="obs-stage-row obs-stage-row--run"><strong title="' + esc(r.title) + '">' + esc(r.title) + '</strong><span class="obs-stage-row-right">' +
          (r.count > 1 ? '<span class="obs-stage-pill">×' + esc(r.count) + '</span>' : "") +
          '<time>' + esc(clk) + '</time></span></div>';
      }).join("") + '</div>'
    : "";

  const stageHtml = stageRows.length
    ? '<div class="obs-stage-ledger">' + stageRows.map((r) => {
        const clk = r.latestTs ? formatClock(new Date(r.latestTs)) : "—";
        const pillCls = r.verdict === "PASS" || r.verdict === "OK"
          ? " is-pass"
          : (r.verdict === "FAIL" || r.verdict === "ERROR" ? " is-fail" : (r.verdict === "WARN" ? " is-warn" : ""));
        const pillTxt = r.verdict || (r.finished ? "完成" : "已启动");
        return '<div class="obs-stage-row"><strong title="' + esc(r.name) + '">' + esc(r.name) + '</strong><span class="obs-stage-row-right">' +
          '<span class="obs-stage-pill' + pillCls + '">' + esc(pillTxt) + '</span>' +
          '<time>' + esc(clk) + '</time></span></div>';
      }).join("") + '</div>'
    : "";

  return '<details class="obs-sev-group obs-sev-group--lifecycle">' +
    '<summary class="obs-sev-group-head"><span class="obs-sev-group-title">实验阶段与运行生命周期</span><span class="obs-sev-group-meta">' + esc(summaryBits.join(" · ")) + '</span></summary>' +
    '<div class="obs-sev-group-body">' + runHtml + stageHtml + '</div>' +
  '</details>';
}
