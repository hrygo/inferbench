"use strict";
// Step 3 Scoring Policy Contract, Sticky Studio Blueprint Sidebar & YAML Dumper (aligned with canonical ScoringPolicy).

(function (globalScope) {
  const PRESET_ALIASES = {
    realtime_chat: "interactive_chat",
    throughput_cost: "throughput_first",
    long_ctx_thinking: "long_context_reasoning",
    quality_lossless: "quality_locked",
  };
  const SCORING_PRESETS = {
    interactive_chat: {
      label: "实时对话交互", desc: "TTFT ≤800ms · TPOT ≤35ms",
      weights: { goodput: 0.30, ttft_p95: 0.30, cache_hit_rate: 0.10, tpot_p95: 0.25, hbm_headroom: 0.05 },
      slo: { ttft_green: 800, ttft_yellow: 1500, tpot_green: 35, tpot_yellow: 45, cache_green: 85, cache_yellow: 75 },
      mode: "hard_veto",
    },
    throughput_first: {
      label: "高吞吐成本优先", desc: "Goodput 60% · 成本导向",
      weights: { goodput: 0.60, ttft_p95: 0.10, cache_hit_rate: 0.00, tpot_p95: 0.15, hbm_headroom: 0.15 },
      slo: { ttft_green: 2500, ttft_yellow: 5000, tpot_green: 50, tpot_yellow: 70, cache_green: 85, cache_yellow: 75 },
      mode: "hard_veto",
    },
    long_context_reasoning: {
      label: "长上下文 / 思考", desc: "推荐 · 128K Prefill 契约",
      weights: { goodput: 0.35, ttft_p95: 0.25, cache_hit_rate: 0.20, tpot_p95: 0.15, hbm_headroom: 0.05 },
      slo: { ttft_green: 8000, ttft_yellow: 15000, tpot_green: 45, tpot_yellow: 60, cache_green: 85, cache_yellow: 75 },
      mode: "hard_veto",
    },
    offline_batch: {
      label: "离线批处理", desc: "Goodput 80% · 无延迟门禁",
      weights: { goodput: 0.80, ttft_p95: 0.00, cache_hit_rate: 0.05, tpot_p95: 0.05, hbm_headroom: 0.10 },
      slo: { ttft_green: 30000, ttft_yellow: 60000, tpot_green: 100, tpot_yellow: 150, cache_green: 80, cache_yellow: 65 },
      mode: "soft_penalty",
    },
    quality_locked: {
      label: "质量无损调优", desc: "PPL / Pass@1 零退化",
      weights: { goodput: 0.45, ttft_p95: 0.15, cache_hit_rate: 0.20, tpot_p95: 0.15, hbm_headroom: 0.05 },
      slo: { ttft_green: 2000, ttft_yellow: 3500, tpot_green: 45, tpot_yellow: 55, cache_green: 90, cache_yellow: 85 },
      mode: "hard_veto",
    },
    strict_pareto: {
      label: "严苛帕累托（兼容）", desc: "全维无退化约束",
      weights: { goodput: 0.35, ttft_p95: 0.20, cache_hit_rate: 0.15, tpot_p95: 0.25, hbm_headroom: 0.05 },
      slo: { ttft_green: 2000, ttft_yellow: 3000, tpot_green: 45, tpot_yellow: 50, cache_green: 90, cache_yellow: 85 },
      mode: "hard_veto",
    },
  };
  const WEIGHT_META = [
    ["goodput", "Goodput 吞吐", "accent"],
    ["ttft_p95", "TTFT P95", "cyan"],
    ["cache_hit_rate", "Cache 命中率", "violet"],
    ["tpot_p95", "TPOT P95", "success"],
    ["hbm_headroom", "HBM 余量", "muted"],
  ];
  const BAR_TONES = ["accent", "cyan", "success", "violet", "muted"];

  function _byId(id) { return typeof $ === "function" ? $(id) : (typeof document !== "undefined" ? document.getElementById(id) : null); }
  function _esc(v) {
    if (typeof esc === "function") return esc(v);
    return String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function _clone(v) { return v && typeof v === "object" ? JSON.parse(JSON.stringify(v)) : v; }
  function _ico(name) {
    if (typeof iconSvg === "function") return iconSvg(name, "ui-icon--xs");
    return '<svg class="ui-icon ui-icon--xs" viewBox="0 0 24 24" aria-hidden="true"><use href="#' + _esc(name) + '"></use></svg>';
  }
  function _shortAtom(studyUi, aid) {
    const cat = (studyUi && studyUi.atomCatalog) || (typeof catalogCache !== "undefined" ? catalogCache : null);
    if (cat && Array.isArray(cat.atoms)) {
      const hit = cat.atoms.find((a) => a.atom_id === aid);
      if (hit) return String(hit.title || aid).replace(/\s*[（(][A-Za-z0-9\s\-_/+→·.,%&]+[)）]\s*$/, "").trim().slice(0, 10);
    }
    return String(aid).replace(/_/g, " ").slice(0, 12);
  }
  function _hashPreview(obj) {
    const s = JSON.stringify(obj || {});
    let h1 = 2166136261, h2 = 2246822519;
    for (let i = 0; i < s.length; i += 1) {
      const c = s.charCodeAt(i);
      h1 = Math.imul(h1 ^ c, 16777619) >>> 0;
      h2 = Math.imul(h2 ^ (c + i), 3266489917) >>> 0;
    }
    return "sha256:" + h1.toString(16).padStart(8, "0") + h2.toString(16).padStart(8, "0").slice(0, 4) + "…";
  }

  function recommendScoringPreset(studyUi, stages) {
    const st = Array.isArray(stages) ? stages : [];
    const ids = new Set(st.map((s) => s.atom_id));
    const maxTok = st.reduce((m, s) => Math.max(m, Number(s.prompt_tokens || 0)), 0);
    const steady = studyUi.wizardScoringBasis === "steady_state";
    if (maxTok >= 65536 || ids.has("context_length_ladder") || ids.has("long_context_ladder") || ids.has("reasoning_cot_asymmetric")) {
      const tokLbl = maxTok >= 1024 ? (Math.round(maxTok / 1024) + "K") : "长上下文";
      return {
        presetId: "long_context_reasoning",
        reason: "已根据步骤 2 调优的「" + tokLbl + " 上下文" + (steady ? " + 稳态窗口 (trim " + Math.round((studyUi.wizardTrimPct || 0.1) * 100) + "%)" : "") + "」自动推荐：长上下文 / 思考（放宽 TTFT SLO 至 8000/15000ms，避免长 Prefill 被误杀）",
        shortHint: "检测到 " + tokLbl + " 上下文" + (steady ? " + 稳态口径" : "") + "，下一步将自动推荐「长上下文 / 思考」打分契约并放宽 TTFT SLO",
      };
    }
    if (ids.has("intel_5d_eval") || ids.has("tool_call_structured_gate") || ids.has("parity_logprobs_check")) {
      return {
        presetId: "quality_locked",
        reason: "检测到质量门禁/评测负载，推荐「质量无损调优」（强调 Cache 与无退化约束）",
        shortHint: "检测到质量评测负载，下一步推荐「质量无损调优」打分契约",
      };
    }
    if (ids.has("goodput_concurrency_sweep") || ids.has("concurrency_sweep") || ids.has("heavy_tail_trace_replay")) {
      return {
        presetId: "throughput_first",
        reason: "检测到容量定容/并发扫描负载，推荐「高吞吐成本优先」（Goodput 权重 60%）",
        shortHint: "检测到容量定容负载，下一步推荐「高吞吐成本优先」打分契约",
      };
    }
    return {
      presetId: "interactive_chat",
      reason: "默认推荐「实时对话交互」契约（TTFT ≤800ms · TPOT ≤35ms · 硬否决）",
      shortHint: "下一步将推荐「实时对话交互」打分策略，可按业务微调权重与 SLO",
    };
  }

  function applyPresetToState(studyUi, presetId, touched) {
    const pid = PRESET_ALIASES[presetId] || presetId;
    const p = SCORING_PRESETS[pid] || SCORING_PRESETS.interactive_chat;
    studyUi.wizardScoringPolicy = Object.assign({}, studyUi.wizardScoringPolicy || {}, {
      preset_id: SCORING_PRESETS[pid] ? pid : "interactive_chat",
      weights: _clone(p.weights),
      slo_targets: _clone(p.slo),
      guardrail_violation_mode: p.mode,
      touched: Boolean(touched),
    });
    syncStageWeightsWithAtoms(studyUi, false);
  }

  function ensurePolicyState(studyUi, resolvedStages) {
    if (!studyUi.wizardScoringPolicy || !studyUi.wizardScoringPolicy.weights) {
      const rec = recommendScoringPreset(studyUi, resolvedStages || []);
      studyUi.wizardScoringPolicy = { preset_id: rec.presetId, stage_weights: {}, touched: false };
      applyPresetToState(studyUi, rec.presetId, false);
    }
    if (!studyUi.wizardScoringPolicy.touched && resolvedStages && resolvedStages.length) {
      const rec = recommendScoringPreset(studyUi, resolvedStages);
      if (studyUi.wizardScoringPolicy.preset_id !== rec.presetId) applyPresetToState(studyUi, rec.presetId, false);
    }
    syncStageWeightsWithAtoms(studyUi, false);
    return studyUi.wizardScoringPolicy;
  }

  function resetPolicyState(studyUi) {
    studyUi.wizardScoringPolicy = null;
  }

  function syncStageWeightsWithAtoms(studyUi, forceRebalance) {
    const tune = globalScope.InferBenchStudyTune;
    const atoms = tune ? tune.getSelectedAtomIds(studyUi) : ["baseline_smoke"];
    const pol = studyUi.wizardScoringPolicy || (studyUi.wizardScoringPolicy = { preset_id: "interactive_chat", weights: _clone(SCORING_PRESETS.interactive_chat.weights), slo_targets: _clone(SCORING_PRESETS.interactive_chat.slo), guardrail_violation_mode: "hard_veto", stage_weights: {}, touched: false });
    const prev = pol.stage_weights || {};
    const scoringAtoms = atoms.filter((a) => a !== "baseline_smoke" && a !== "cache_cleanup");
    const sameSet = !forceRebalance && Object.keys(prev).length === atoms.length && atoms.every((a) => prev[a] !== undefined);
    if (sameSet) return;
    const next = {};
    atoms.forEach((a) => { next[a] = 0; });
    if (scoringAtoms.length) {
      const basePct = Math.floor(100 / scoringAtoms.length);
      let rem = 100 - basePct * scoringAtoms.length;
      scoringAtoms.forEach((a, i) => {
        next[a] = basePct + (i === 0 ? rem : 0);
      });
    } else if (atoms.length) {
      next[atoms[0]] = 100;
    }
    pol.stage_weights = next;
  }

  function _rebalanceWeights(weights, changedKey, newPct) {
    const clamped = Math.max(0, Math.min(100, Math.round(newPct)));
    const others = WEIGHT_META.map(([k]) => k).filter((k) => k !== changedKey);
    const otherSum = others.reduce((s, k) => s + Number(weights[k] || 0), 0);
    const remain = Math.max(0, 100 - clamped);
    const out = {};
    out[changedKey] = clamped / 100;
    let allocated = clamped;
    others.forEach((k, idx) => {
      if (idx === others.length - 1) out[k] = Math.max(0, 100 - allocated) / 100;
      else {
        const share = otherSum > 0 ? Math.round((Number(weights[k] || 0) / otherSum) * remain) : Math.floor(remain / others.length);
        out[k] = share / 100;
        allocated += share;
      }
    });
    return out;
  }

  function renderStep3Policy(studyUi) {
    const host = _byId("sc-step3-content");
    if (!host) return;
    const tune = globalScope.InferBenchStudyTune;
    const stages = tune ? tune.computeStudyResolvedStages(studyUi) : [];
    const pol = ensurePolicyState(studyUi, stages);
    const rec = recommendScoringPreset(studyUi, stages);
    const wPct = {};
    let wTotal = 0;
    WEIGHT_META.forEach(([k]) => { wPct[k] = Math.round(Number(pol.weights[k] || 0) * 100); wTotal += wPct[k]; });
    const atoms = tune ? tune.getSelectedAtomIds(studyUi) : [];
    const sw = pol.stage_weights || {};
    const swTotal = atoms.reduce((s, a) => s + Math.round(Number(sw[a] || 0)), 0);
    const reps = Math.max(1, Number((_byId("sc-replicates") && _byId("sc-replicates").value) || 3) || 3);
    const basisTxt = studyUi.wizardScoringBasis === "steady_state" ? "steady_state" : "full_span";

    const presetCards = Object.entries(SCORING_PRESETS).map(([pid, cfg]) => {
      const active = pol.preset_id === pid;
      return '<button type="button" class="study-l1-card' + (active ? " is-active" : "") + '" data-sc-preset="' + _esc(pid) + '">' +
        '<div class="study-l1-top"><strong>' + _esc(cfg.label) + '</strong>' + (active ? _ico("ic-check") : "") + '</div>' +
        '<span>' + _esc(cfg.desc) + '</span></button>';
    }).join("");

    const slidersHtml = WEIGHT_META.map(([k, lbl, tone]) =>
      '<label class="study-weight-row" data-tone="' + tone + '">' +
        '<span class="study-weight-lbl">' + _esc(lbl) + '</span>' +
        '<input type="range" min="0" max="100" step="5" value="' + wPct[k] + '" data-sc-weight="' + k + '" aria-label="' + _esc(lbl) + '权重" />' +
        '<span class="study-weight-val">' + wPct[k] + '%</span>' +
      '</label>'
    ).join("");

    const scoringAtoms = atoms.filter((a) => a !== "baseline_smoke" && a !== "cache_cleanup");
    const swInputs = scoringAtoms.map((a) =>
      '<label class="study-sw-item"><span class="study-sw-name">' + _esc(_shortAtom(studyUi, a)) + '</span>' +
      '<span class="study-sw-inp"><input type="number" min="0" max="100" step="5" value="' + Math.round(Number(sw[a] || 0)) + '" data-sc-sw="' + _esc(a) + '" aria-label="' + _esc(_shortAtom(studyUi, a)) + '流量权重" />%</span></label>'
    ).join("");
    const swBar = scoringAtoms.map((a, i) =>
      '<div class="study-sw-seg is-' + BAR_TONES[i % BAR_TONES.length] + '" style="width:' + Math.max(0, Number(sw[a] || 0)) + '%"></div>'
    ).join("");

    const applyRecBtn = (pol.preset_id !== rec.presetId)
      ? '<button type="button" class="btn btn--secondary btn--small" data-sc-apply-rec="' + _esc(rec.presetId) + '">采纳推荐</button>' : "";

    host.innerHTML =
      '<div class="study-rec-banner">' + _ico("ic-spark") + '<span>' + _esc(rec.reason) + '</span>' + applyRecBtn + '</div>' +
      '<section class="study-wiz-section">' +
        '<div class="study-wiz-sec-head-row"><strong>L1 场景预设选择</strong><span class="study-arms-hint">选择预设后自动填充 L2 权重与 SLO 契约</span></div>' +
        '<div class="study-l1-grid">' + presetCards + '</div>' +
      '</section>' +
      '<section class="study-wiz-section study-l2-grid">' +
        '<div class="study-l2-col">' +
          '<div class="study-wiz-sec-head-row"><strong>L2 权重微调（归一化 100%）</strong><span class="study-badge-mono' + (wTotal === 100 ? "" : " is-warn") + '">' + wTotal + '%</span></div>' +
          '<div class="study-weights-box">' + slidersHtml + '</div>' +
        '</div>' +
        '<div class="study-l2-col">' +
          '<strong>SLO 绿 / 黄阈值与阶段流量权重</strong>' +
          '<div class="study-slo-grid">' +
            '<div class="study-slo-card"><span>TTFT (ms)</span><div><input class="is-green" type="number" min="50" value="' + _esc(pol.slo_targets.ttft_green) + '" data-sc-slo="ttft_green" aria-label="TTFT 绿区" /><span>/</span><input class="is-yellow" type="number" min="50" value="' + _esc(pol.slo_targets.ttft_yellow) + '" data-sc-slo="ttft_yellow" aria-label="TTFT 黄区" /></div></div>' +
            '<div class="study-slo-card"><span>TPOT (ms)</span><div><input class="is-green" type="number" min="5" value="' + _esc(pol.slo_targets.tpot_green) + '" data-sc-slo="tpot_green" aria-label="TPOT 绿区" /><span>/</span><input class="is-yellow" type="number" min="5" value="' + _esc(pol.slo_targets.tpot_yellow) + '" data-sc-slo="tpot_yellow" aria-label="TPOT 黄区" /></div></div>' +
            '<div class="study-slo-card"><span>Cache (%)</span><div><input class="is-green" type="number" min="0" max="100" value="' + _esc(pol.slo_targets.cache_green) + '" data-sc-slo="cache_green" aria-label="Cache 绿区" /><span>/</span><input class="is-yellow" type="number" min="0" max="100" value="' + _esc(pol.slo_targets.cache_yellow) + '" data-sc-slo="cache_yellow" aria-label="Cache 黄区" /></div></div>' +
          '</div>' +
          '<div class="study-guardrail-row"><span>护栏违例裁决方式</span><div class="segmented segmented--mini">' +
            '<button type="button" class="study-seg-btn' + (pol.guardrail_violation_mode === "hard_veto" ? " is-active is-danger" : "") + '" data-sc-vmode="hard_veto">硬否决</button>' +
            '<button type="button" class="study-seg-btn' + (pol.guardrail_violation_mode === "soft_penalty" ? " is-active" : "") + '" data-sc-vmode="soft_penalty">软扣分</button>' +
          '</div></div>' +
          '<div class="study-sw-box"><div class="study-sw-head"><span>阶段流量权重占比</span><div><small>基准冒烟 0%（仅门禁）</small><span class="study-badge-ok' + (swTotal === 100 ? "" : " is-warn") + '">合计 ' + swTotal + '%</span></div></div>' +
          '<div class="study-sw-inputs">' + (swInputs || '<span class="study-muted">当前仅含冒烟阶段</span>') + '</div>' +
          '<div class="study-sw-bar">' + swBar + '</div></div>' +
        '</div>' +
      '</section>' +
      '<section class="study-wiz-section">' +
        '<div class="study-wiz-sec-head-row"><strong>Scorecard v2 四层裁决契约预览</strong><span class="study-mono-muted">Locked Policy · 防 p-hacking</span></div>' +
        '<div class="study-contract-grid">' +
          '<div class="study-contract-cell"><strong>L0 可信与可比门禁</strong><span>n=' + reps + ' 轮 · ' + basisTxt + ' · error=0</span></div>' +
          '<div class="study-contract-cell"><strong>L1 物理底线 &amp; SLO</strong><span>TTFT≤' + _esc(pol.slo_targets.ttft_green) + ' · TPOT≤' + _esc(pol.slo_targets.tpot_green) + ' · ' + (pol.guardrail_violation_mode === "hard_veto" ? "硬否决" : "软扣分") + '</span></div>' +
          '<div class="study-contract-cell is-accent"><strong>L2 平滑效用打分</strong><span>基线锚定 60.0 · 无秩反转</span></div>' +
          '<div class="study-contract-cell is-ok"><strong>L3 多重比较裁决</strong><span>Holm-Bonferroni · 6 类裁决</span></div>' +
        '</div>' +
      '</section>';
  }

  function _armDiffRowsHtml(studyUi) {
    const arms = studyUi.wizardArms || [];
    const ctrl = arms.find((a) => a.role === "control") || arms[0];
    if (!ctrl) return "";
    const parse = (globalScope.InferBenchStudyWizard && globalScope.InferBenchStudyWizard.parseCliParamsText) || (() => ({}));
    const base = parse(ctrl.cli_params_text || "");
    const others = arms.filter((a) => a !== ctrl);
    if (!others.length) return '<div class="study-muted">待添加挑战臂</div>';
    return others.map((a) => {
      const mine = parse(a.cli_params_text || "");
      const diffs = Array.from(new Set([...Object.keys(base), ...Object.keys(mine)]))
        .filter((k) => JSON.stringify(base[k]) !== JSON.stringify(mine[k]))
        .map((k) => (base[k] !== undefined ? (k + " " + base[k] + "→" + mine[k]) : (k + "=" + mine[k])));
      return '<div class="study-diff-row"><strong>' + _esc(a.label || "B?") + '</strong><span>' + _esc(diffs.length ? diffs.join(", ") : "尚未填写参数差异") + '</span></div>';
    }).join("");
  }

  function renderStudioSidebar(studyUi) {
    const aside = _byId("sc-studio-sidebar");
    if (!aside) return;
    const step = Number(studyUi.wizardStep || 1);
    const tune = globalScope.InferBenchStudyTune;
    const stages = tune ? tune.computeStudyResolvedStages(studyUi) : [];
    const arms = studyUi.wizardArms || [];
    const reps = Math.max(1, Number((_byId("sc-replicates") && _byId("sc-replicates").value) || 3) || 3);
    const align = (_byId("sc-alignment") && _byId("sc-alignment").value) || "same_host_serial";
    const alignLbl = align === "same_host_serial" ? "同节点串行" : (align === "matched_node_parallel" ? "同构节点并行" : "并行探索+串行决赛");
    const nameOk = Boolean(_byId("sc-name") && _byId("sc-name").value.trim());
    const armsOk = arms.length >= 2 && new Set(arms.map((a) => String(a.label || "").trim())).size === arms.length;
    const tunedCount = Object.keys(studyUi.wizardAtomOverrides || {}).length;
    const perArmSec = stages.reduce((s, r) => s + Number(r.estimated_duration_sec || 30), 0);
    const totalMin = Math.max(1, Math.round((perArmSec * arms.length * reps) / 60));
    const singleMin = Math.max(1, Math.round((perArmSec * reps) / 60));
    const suiteHash = tune ? tune.computeStudyChecksumPreview(studyUi) : "待生成";
    const pol = ensurePolicyState(studyUi, stages);
    const polHash = _hashPreview({ preset: pol.preset_id, w: pol.weights, s: pol.slo_targets, m: pol.guardrail_violation_mode, sw: pol.stage_weights });
    const rec = recommendScoringPreset(studyUi, stages);
    const checks = [
      [nameOk, nameOk ? "实验名称与服务已配置" : "请填写实验名称"],
      [armsOk, armsOk ? (arms.length + " 臂标签唯一无冲突") : "实验臂配置待完善"],
      [stages.length > 0, stages.length > 0 ? (stages.length + " 阶段控制变量已校验") : "步骤 2 待编排场景负载"],
      [step >= 3 || Boolean(pol.preset_id), "权重归一化 " + WEIGHT_META.reduce((s, [k]) => s + Math.round(Number(pol.weights[k] || 0) * 100), 0) + "%"],
    ];
    const readyCount = checks.filter((c) => c[0]).length;
    const checklistHtml = '<ul class="study-side-checklist">' + checks.map(([ok, txt]) =>
      '<li class="' + (ok ? "is-ok" : "") + '"><span>' + (ok ? "✓" : "○") + '</span><span>' + _esc(txt) + '</span></li>'
    ).join("") + '</ul>';

    let body = "";
    if (step === 1) {
      body =
        '<div class="study-side-card"><div class="study-side-row"><span>算力预算估算</span><strong>' + _esc(alignLbl) + '</strong></div>' +
          '<div class="study-side-big">' + arms.length + ' 臂 × ' + reps + ' 轮 = ' + (arms.length * reps) + ' 轮基准运行</div>' +
          '<div class="study-side-sub">待 Step 2 确定阶段数后精确估算耗时 · ' + (reps >= 3 ? "95% CI + Holm-Bonferroni" : (reps === 2 ? "双轮极差" : "单次点估计")) + '</div></div>' +
        '<div class="study-side-card"><div class="study-side-row"><strong>臂间参数差异预览</strong><span>vs ' + _esc((arms[0] && arms[0].label) || "A0") + '</span></div>' +
          '<div class="study-diff-list">' + _armDiffRowsHtml(studyUi) + '</div></div>' +
        '<div><strong class="study-side-sec-lbl">实时预检清单</strong>' + checklistHtml + '</div>' +
        '<div class="study-hash-card"><div><span>suite_checksum</span><span>待 Step 2 生成</span></div><div><span>scoring_policy_sha256</span><span>待 Step 3 固化</span></div></div>';
    } else if (step === 2) {
      const bpRows = stages.map((st) =>
        '<button type="button" class="study-bp-row' + (st.is_tuned ? " is-tuned" : "") + '" data-side-tune="' + _esc(st.atom_id) + '" data-side-idx="' + st.stage_idx + '">' +
          '<span class="study-bp-row-lbl">' + _esc(_shortPad(st.seq_no) + " " + st.stage_label + (st.is_tuned ? " [已调优]" : "")) + '</span>' +
          '<span class="study-bp-row-meta">c=' + st.concurrency + ' n=' + st.num_requests + ' · ' + _esc(st.engine) + '</span></button>'
      ).join("");
      body =
        '<div class="study-side-card"><div class="study-side-big">' + arms.length + ' 臂 × ' + reps + ' 轮 × ' + stages.length + ' 阶段 = ' + (arms.length * reps * stages.length) + ' 阶段运行</div>' +
          '<div class="study-side-row"><strong class="study-side-est">~' + totalMin + ' min</strong><span>单臂 ~' + singleMin + ' min · ' + (reps >= 3 ? "95% CI + Holm" : "点估计") + '</span></div></div>' +
        '<div class="study-hash-single"><code>suite_checksum: ' + _esc(suiteHash) + '</code><span>' + (tunedCount ? ("含 " + tunedCount + " 项自定义调优") : "默认模板") + '</span></div>' +
        '<div class="study-bp-box"><strong class="study-side-sec-lbl">执行阶段蓝图（点击可调优）</strong><div class="study-bp-list">' + (bpRows || '<p class="study-muted">暂无阶段</p>') + '</div></div>' +
        '<div class="study-side-hint">' + _esc(rec.shortHint) + '</div>';
    } else {
      const pLabel = (SCORING_PRESETS[pol.preset_id] && SCORING_PRESETS[pol.preset_id].label) || "自定义策略";
      const modeLbl = pol.guardrail_violation_mode === "hard_veto" ? "硬否决" : "软扣分";
      body =
        '<div class="study-side-card study-kv-card"><strong class="study-side-sec-lbl">实验配置全貌快照</strong>' +
          '<div><span>拓扑与实验臂</span><strong>' + arms.length + ' 臂 (' + _esc(arms.map((a) => a.label).join("/")) + ')</strong></div>' +
          '<div><span>负载与阶段</span><strong>' + (tune ? tune.getSelectedAtomIds(studyUi).length : 0) + ' 项负载 · ' + stages.length + ' 阶段' + (tunedCount ? " (已调优)" : "") + '</strong></div>' +
          '<div><span>发压与口径</span><strong>' + reps + ' 轮/臂 · ' + _esc(studyUi.wizardScoringBasis === "steady_state" ? "steady_state" : "full_span") + '</strong></div>' +
          '<div><span>打分与护栏</span><strong>' + _esc(pLabel + " · " + modeLbl) + '</strong></div></div>' +
        '<div class="study-hash-card is-locked"><div><code>suite_checksum: ' + _esc(suiteHash) + '</code><small>' + arms.length + ' 臂 × ' + reps + ' 轮 × ' + stages.length + ' 阶段，含 ' + tunedCount + ' 项参数调优</small></div>' +
          '<div class="is-sep"><code>scoring_policy_sha256: ' + _esc(polHash) + '</code><small>启动后固化用于正式裁决，事后可无损试算</small></div></div>' +
        '<div><strong class="study-side-sec-lbl">完整预检通过清单</strong>' + checklistHtml + '</div>' +
        '<div class="study-hash-single"><span>调度摘要：' + _esc(alignLbl) + ' · 预估 ~' + totalMin + ' min</span></div>';
    }

    aside.innerHTML =
      '<div class="study-side-head"><h3>' + (step === 3 ? "最终实验契约与启动复核" : "实时实验蓝图与契约摘要") + '</h3>' +
      '<span class="study-side-badge' + (step === 3 && readyCount === 4 ? " is-ok" : "") + '">' + (step === 3 ? ("就绪 " + readyCount + "/4") : ("Step " + step + " / 3")) + '</span></div>' + body;
  }

  function _shortPad(n) { return n < 10 ? ("0" + n) : String(n); }

  function buildScoringPolicyPayload(studyUi) {
    const pol = studyUi && studyUi.wizardScoringPolicy;
    if (!pol || !pol.weights) return null;
    if (pol.preset_id === "strict_pareto") return { preset_id: "strict_pareto", mode: "strict_pareto" };
    const tune = globalScope.InferBenchStudyTune;
    const atoms = tune ? tune.getSelectedAtomIds(studyUi) : [];
    const sw = {};
    let swSum = 0;
    atoms.forEach((a) => {
      const v = Math.max(0, Math.round(Number((pol.stage_weights || {})[a] || 0)));
      sw[a] = Math.round((v / 100) * 10000) / 10000;
      swSum += sw[a];
    });
    const out = {
      preset_id: pol.preset_id || "custom",
      weights: _clone(pol.weights),
      slo_targets: {
        ttft_p95_ms: { green_max: Number(pol.slo_targets.ttft_green), yellow_max: Number(pol.slo_targets.ttft_yellow) },
        tpot_p95_ms: { green_max: Number(pol.slo_targets.tpot_green), yellow_max: Number(pol.slo_targets.tpot_yellow) },
        cache_hit_rate: { green_min: Math.round(Number(pol.slo_targets.cache_green)) / 100, yellow_min: Math.round(Number(pol.slo_targets.cache_yellow)) / 100 },
      },
      guardrail_violation_mode: pol.guardrail_violation_mode || "hard_veto",
    };
    if (swSum >= 0.99 && swSum <= 1.01) out.stage_weights = sw;
    return out;
  }

  function dumpStudySpecYaml(obj, indent) {
    const pad = "  ".repeat(indent || 0);
    if (obj === null || obj === undefined) return "null";
    if (typeof obj === "boolean" || typeof obj === "number") return String(obj);
    if (typeof obj === "string") return /^[A-Za-z0-9_.\-/]+$/.test(obj) ? obj : JSON.stringify(obj);
    if (Array.isArray(obj)) {
      if (!obj.length) return "[]";
      if (obj.every((x) => x === null || typeof x !== "object")) return "[" + obj.map((x) => dumpStudySpecYaml(x, 0)).join(", ") + "]";
      return obj.map((item) => {
        if (item && typeof item === "object" && !Array.isArray(item)) {
          const lines = dumpStudySpecYaml(item, (indent || 0) + 1).split("\n");
          return pad + "- " + lines[0].trimStart() + (lines.length > 1 ? "\n" + lines.slice(1).join("\n") : "");
        }
        return pad + "- " + dumpStudySpecYaml(item, (indent || 0) + 1);
      }).join("\n");
    }
    const keys = Object.keys(obj);
    if (!keys.length) return "{}";
    return keys.map((k) => {
      const v = obj[k];
      if (v && typeof v === "object" && ((Array.isArray(v) && v.length && typeof v[0] === "object") || (!Array.isArray(v) && Object.keys(v).length))) {
        return pad + k + ":\n" + dumpStudySpecYaml(v, (indent || 0) + 1);
      }
      return pad + k + ": " + dumpStudySpecYaml(v, 0);
    }).join("\n");
  }

  function bindPolicyEvents(studyUi, onChanged) {
    const notify = () => { if (typeof onChanged === "function") onChanged(); };
    const host = _byId("sc-step3-content");
    if (host && host.addEventListener) {
      host.addEventListener("click", (e) => {
        const pre = e.target.closest("[data-sc-preset]");
        if (pre) { applyPresetToState(studyUi, pre.dataset.scPreset, true); studyUi.wizardDirtySource = "form"; notify(); return; }
        const recBtn = e.target.closest("[data-sc-apply-rec]");
        if (recBtn) { applyPresetToState(studyUi, recBtn.dataset.scApplyRec, true); studyUi.wizardDirtySource = "form"; notify(); return; }
        const vm = e.target.closest("[data-sc-vmode]");
        if (vm && studyUi.wizardScoringPolicy) { studyUi.wizardScoringPolicy.guardrail_violation_mode = vm.dataset.scVmode; studyUi.wizardScoringPolicy.touched = true; studyUi.wizardDirtySource = "form"; notify(); }
      });
      host.addEventListener("input", (e) => {
        const pol = studyUi.wizardScoringPolicy;
        if (!pol) return;
        const wk = e.target.dataset && e.target.dataset.scWeight;
        if (wk) { pol.weights = _rebalanceWeights(pol.weights, wk, Number(e.target.value)); pol.preset_id = "custom"; pol.touched = true; studyUi.wizardDirtySource = "form"; notify(); return; }
        const sk = e.target.dataset && e.target.dataset.scSlo;
        if (sk) { pol.slo_targets[sk] = Number(e.target.value) || 0; pol.touched = true; studyUi.wizardDirtySource = "form"; return; }
        const swk = e.target.dataset && e.target.dataset.scSw;
        if (swk) { pol.stage_weights[swk] = Math.max(0, Math.min(100, Number(e.target.value) || 0)); pol.touched = true; studyUi.wizardDirtySource = "form"; }
      });
      host.addEventListener("change", (e) => {
        if (e.target.dataset && (e.target.dataset.scSlo || e.target.dataset.scSw)) notify();
      });
    }
    const side = _byId("sc-studio-sidebar");
    if (side && side.addEventListener) {
      side.addEventListener("click", (e) => {
        const row = e.target.closest("[data-side-tune]");
        if (row && globalScope.InferBenchStudyTune) {
          globalScope.InferBenchStudyTune.openStudyTuneDrawer(studyUi, row.dataset.sideTune, Number(row.dataset.sideIdx), row);
        }
      });
    }
  }

  function refreshStudioPanels(studyUi) {
    const tune = globalScope.InferBenchStudyTune;
    if (tune) {
      tune.renderStudyStep2Catalog(studyUi);
      tune.renderStudyWorkloadMatrix(studyUi);
      tune.renderStudyExecPolicyBar(studyUi);
    }
    if (globalScope.InferBenchStudyWizard && globalScope.InferBenchStudyWizard.renderSelectedAtomsStrip) {
      globalScope.InferBenchStudyWizard.renderSelectedAtomsStrip(studyUi.atomCatalog, studyUi);
    }
    if (Number(studyUi.wizardStep || 1) === 3) renderStep3Policy(studyUi);
    renderStudioSidebar(studyUi);
    if (globalScope.InferBenchStudyWizard && globalScope.InferBenchStudyWizard.updateCreateSummary) {
      globalScope.InferBenchStudyWizard.updateCreateSummary(studyUi);
    }
  }

  function bindStudioShellEvents(studyUi, renderArms) {
    const on = (id, ev, fn) => { const el = _byId(id); if (el && el.addEventListener) el.addEventListener(ev, fn); };
    const wiz = () => globalScope.InferBenchStudyWizard;
    on("sc-stepper", "click", (e) => {
      const btn = e.target.closest("[data-wizard-step]");
      if (btn && wiz() && wiz().setWizardStep) wiz().setWizardStep(Number(btn.dataset.wizardStep), studyUi);
    });
    on("sc-btn-prev", "click", () => { if (wiz() && wiz().setWizardStep) wiz().setWizardStep((studyUi.wizardStep || 1) - 1, studyUi); });
    on("sc-btn-next", "click", () => { if (wiz() && wiz().setWizardStep) wiz().setWizardStep((studyUi.wizardStep || 1) + 1, studyUi); });
    on("sc-btn-precheck", "click", () => {
      if (!wiz() || !wiz().validateWizardBeforeSubmit) return;
      const chk = wiz().validateWizardBeforeSubmit(studyUi);
      const errEl = _byId("study-create-error");
      if (errEl) { errEl.hidden = chk.ok; errEl.textContent = chk.ok ? "" : chk.message; }
      if (chk.ok && typeof showToast === "function") showToast("静态预检通过，可继续配置或创建实验", "ok");
    });
    on("sc-btn-export-yaml", "click", () => {
      if (!wiz() || typeof Blob === "undefined") return;
      const yaml = dumpStudySpecYaml(wiz().buildSpecFromWizard(studyUi), 0) + "\n";
      const blob = new Blob([yaml], { type: "text/yaml;charset=utf-8" });
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob); a.download = "study-spec.yaml"; a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    });
    on("create-study-dialog", "cancel", (e) => {
      if (globalScope.InferBenchStudyTune && globalScope.InferBenchStudyTune.isDrawerOpen()) {
        e.preventDefault(); globalScope.InferBenchStudyTune.closeStudyTuneDrawer(studyUi);
      }
    });
    on("create-study-dialog", "close", () => {
      if (globalScope.InferBenchStudyTune && globalScope.InferBenchStudyTune.isDrawerOpen()) {
        globalScope.InferBenchStudyTune.closeStudyTuneDrawer(studyUi);
      }
    });
    on("create-study-dialog", "keydown", (e) => {
      if (e.key === "Escape" && globalScope.InferBenchStudyTune && globalScope.InferBenchStudyTune.isDrawerOpen()) {
        e.preventDefault(); e.stopPropagation(); globalScope.InferBenchStudyTune.closeStudyTuneDrawer(studyUi);
      }
    });
    on("sc-arms-list", "click", (e) => {
      const dup = e.target.closest("[data-dup-arm]");
      if (!dup) return;
      const src = (studyUi.wizardArms || [])[Number(dup.dataset.dupArm)];
      if (!src) return;
      const used = new Set(studyUi.wizardArms.map((a) => a.label));
      let k = 1; while (used.has("B" + k)) k += 1;
      studyUi.wizardArms.push(Object.assign({}, src, { label: "B" + k, role: "challenger" }));
      studyUi.wizardDirtySource = "form";
      if (typeof renderArms === "function") renderArms();
      refreshStudioPanels(studyUi);
    });
  }

  globalScope.InferBenchStudyPolicy = {
    SCORING_PRESETS, PRESET_ALIASES, recommendScoringPreset, ensurePolicyState, resetPolicyState,
    syncStageWeightsWithAtoms, renderStep3Policy, renderStudioSidebar, refreshStudioPanels,
    buildScoringPolicyPayload, dumpStudySpecYaml, bindPolicyEvents, bindStudioShellEvents,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
