"use strict";
// Scorecard v2 UI module: 6 scenario presets, wizard L1/L2 policy config,
// 3-layer Decision Hero, anti-p-hacking What-If Sandbox, stacked contribution bars & audit drawer.

(function (globalScope) {
  const FALLBACK_PRESETS = [
    {
      preset_id: "interactive_chat", name: "实时对话交互", mode: "weighted_utility",
      description: "在线助手、客服与 IDE 补全，TTFT/TPOT 双低延迟优先并纳入主显著性判定。",
      goodput_slo_ttft_p95_ms: 800, goodput_slo_tpot_p95_ms: 35, max_error_rate: 0,
      multiplicity_correction: "holm_bonferroni",
      dimensions: [
        { metric: "goodput_tok_s_per_gpu", label: "单卡有效吞吐", weight: 30, unit: "tok/s/GPU" },
        { metric: "ttft_p95_ms", label: "首字延迟 TTFT P95", weight: 30, unit: "ms" },
        { metric: "s2b_tpot_p95_ms", label: "生成延迟 TPOT P95", weight: 25, unit: "ms" },
        { metric: "itl_p99_ms", label: "抖动 ITL P99", weight: 10, unit: "ms" },
        { metric: "hbm_headroom_pct", label: "显存安全余量", weight: 5, unit: "%" },
      ],
    },
    {
      preset_id: "throughput_first", name: "高吞吐成本优先", mode: "weighted_utility",
      description: "内部 API 池、摘要与翻译高并发服务，重单卡吞吐与显存边际。",
      goodput_slo_ttft_p95_ms: 2500, goodput_slo_tpot_p95_ms: 50, max_error_rate: 0,
      multiplicity_correction: "holm_bonferroni",
      dimensions: [
        { metric: "goodput_tok_s_per_gpu", label: "单卡有效吞吐", weight: 60, unit: "tok/s/GPU" },
        { metric: "s2b_tpot_p95_ms", label: "生成延迟 TPOT P95", weight: 15, unit: "ms" },
        { metric: "ttft_p95_ms", label: "首字延迟 TTFT P95", weight: 10, unit: "ms" },
        { metric: "hbm_headroom_pct", label: "显存安全余量", weight: 15, unit: "%" },
      ],
    },
    {
      preset_id: "long_context_reasoning", name: "长上下文 / 思考", mode: "weighted_utility",
      description: "64K–256K RAG 与深度思考模型，解除 2000ms TTFT 硬编码并重视前缀缓存。",
      goodput_slo_ttft_p95_ms: 8000, goodput_slo_tpot_p95_ms: 45, max_error_rate: 0,
      multiplicity_correction: "holm_bonferroni",
      dimensions: [
        { metric: "goodput_tok_s_per_gpu", label: "单卡有效吞吐", weight: 35, unit: "tok/s/GPU" },
        { metric: "ttft_p95_ms", label: "首字延迟 TTFT P95", weight: 25, unit: "ms" },
        { metric: "cache_hit_rate", label: "前缀缓存命中率", weight: 20, unit: "ratio" },
        { metric: "s2b_tpot_p95_ms", label: "生成延迟 TPOT P95", weight: 15, unit: "ms" },
        { metric: "hbm_headroom_pct", label: "显存安全余量", weight: 5, unit: "%" },
      ],
    },
    {
      preset_id: "offline_batch", name: "离线批处理", mode: "weighted_utility",
      description: "批量打标与 ETL 推理，TTFT 仅作诊断，宽松 TPOT 与 0.1% 错误容忍。",
      goodput_slo_ttft_p95_ms: null, goodput_slo_tpot_p95_ms: 100, max_error_rate: 0.001,
      multiplicity_correction: "holm_bonferroni",
      dimensions: [
        { metric: "goodput_tok_s_per_gpu", label: "单卡有效吞吐", weight: 80, unit: "tok/s/GPU" },
        { metric: "efficiency_tok_s_per_gpu", label: "单卡能效吞吐", weight: 15, unit: "tok/s/GPU" },
        { metric: "hbm_headroom_pct", label: "显存安全余量", weight: 5, unit: "%" },
      ],
    },
    {
      preset_id: "quality_locked", name: "质量无损调优", mode: "weighted_utility",
      description: "量化、投机解码对比，强制质量门禁且退化 > 0.5pp 一票否决。",
      goodput_slo_ttft_p95_ms: 2000, goodput_slo_tpot_p95_ms: 45, max_error_rate: 0,
      multiplicity_correction: "holm_bonferroni",
      dimensions: [
        { metric: "goodput_tok_s_per_gpu", label: "单卡有效吞吐", weight: 45, unit: "tok/s/GPU" },
        { metric: "quality_score_pct", label: "质量基准保持率", weight: 25, unit: "%" },
        { metric: "ttft_p95_ms", label: "首字延迟 TTFT P95", weight: 15, unit: "ms" },
        { metric: "s2b_tpot_p95_ms", label: "生成延迟 TPOT P95", weight: 15, unit: "ms" },
      ],
    },
    {
      preset_id: "strict_pareto", name: "严苛帕累托（兼容）", mode: "strict_pareto",
      description: "100% 兼容历史默认红黄绿线与纯帕累托支配裁决，不做标量加权。",
      goodput_slo_ttft_p95_ms: 2000, goodput_slo_tpot_p95_ms: 50, max_error_rate: 0,
      multiplicity_correction: "none",
      dimensions: [],
    },
  ];

  const DECISION_META = {
    CLEAR_WINNER: ["明确胜出", "ok"],
    TRADEOFF_WINNER: ["权衡胜出", "ok"],
    SINGLE_WINNER: ["单一胜出", "ok"],
    DUAL_POOL_COMPLEMENTARY: ["双池互补", "info"],
    EXPLORATORY_LEAD: ["探索性领先", "warn"],
    EQUIVALENT: ["性能持平", "info"],
    INCONCLUSIVE: ["结论未决", "info"],
    NO_VIABLE_CANDIDATE: ["无合格候选", "danger"],
    PENDING: ["待判定", "draft"],
  };

  const GRADE_META = {
    HIGH: ["高置信", "ok"],
    MEDIUM: ["中置信", "info"],
    EXPLORATORY: ["探索性 (n=1)", "warn"],
    UNTRUSTED: ["不可采信", "danger"],
  };

  const ROLE_ZH = { control: "基线", challenger: "挑战", candidate: "挑战", quality_anchor: "质量锚点", finalist: "决赛" };
  const VERDICT_ZH = { PASS_GREEN: "达标通过", PASS_YELLOW: "告警通过", DISQUALIFIED: "不合格", INCOMPARABLE: "不可比", PENDING: "待判定" };
  const SLO_ZH = { GREEN: "绿", YELLOW: "黄", RED: "红", NA: "—" };
  const DIM_COLORS = {
    goodput_tok_s_per_gpu: "var(--accent)",
    efficiency_tok_s_per_gpu: "var(--accent)",
    ttft_p95_ms: "var(--cyan)",
    s2b_tpot_p95_ms: "var(--indigo)",
    itl_p99_ms: "var(--warn-solid)",
    cache_hit_rate: "var(--success-solid)",
    quality_score_pct: "var(--success)",
    hbm_headroom_pct: "var(--ink-tertiary)",
  };

  const _state = {
    presets: FALLBACK_PRESETS.slice(),
    presetsLoaded: false,
    wizPresetId: "interactive_chat",
    wizManual: false,
    wizWeights: {},
    wizTtft: 800,
    wizTpot: 35,
    wizRecReason: "默认推荐「实时对话交互」，综合平衡单卡吞吐、TTFT 与 TPOT。",
    sandboxOpen: false,
    simTimer: 0,
    simPresetId: "",
    simWeights: {},
    simTtft: null,
    simTpot: null,
    simBasis: "full_span",
    simCard: null,
    simBusy: false,
    simErr: "",
  };

  function _esc(v) {
    if (typeof esc === "function") return esc(v);
    return String(v == null ? "" : v).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  function _byId(id) { return typeof $ === "function" ? $(id) : (typeof document !== "undefined" ? document.getElementById(id) : null); }
  function _ico(id) { return '<svg class="ui-icon ui-icon--xs" viewBox="0 0 24 24" aria-hidden="true"><use href="#ic-' + id + '"></use></svg>'; }
  function _getPreset(pid) { return _state.presets.find((p) => p.preset_id === pid) || _state.presets[0] || FALLBACK_PRESETS[0]; }

  function _normalizeWeights(weights) {
    const entries = Object.entries(weights || {}).map(([k, v]) => [k, Math.max(0, Number(v) || 0)]);
    const total = entries.reduce((s, [, v]) => s + v, 0);
    if (total <= 0) return {};
    const out = {};
    entries.forEach(([k, v]) => { out[k] = Math.round((v / total) * 100); });
    const diff = 100 - Object.values(out).reduce((s, v) => s + v, 0);
    if (diff !== 0 && entries.length) {
      const topKey = entries.sort((a, b) => b[1] - a[1])[0][0];
      out[topKey] = Math.max(0, (out[topKey] || 0) + diff);
    }
    return out;
  }

  function _syncWeightsFromPreset(preset) {
    const w = {};
    (preset.dimensions || []).forEach((d) => { if ((d.weight || 0) > 0) w[d.metric] = Number(d.weight); });
    return w;
  }

  function recommendPreset(atoms) {
    const joined = (Array.isArray(atoms) ? atoms : []).map((a) => String(a || "").toLowerCase()).join(" ");
    if (/intel|parity|tool_call|structured_json|quality|spec_decode/.test(joined)) {
      return ["quality_locked", "检测到质量/一致性/投机解码负载，推荐「质量无损调优」并强制质量非劣效硬门禁。"];
    }
    if (/long_context|context_length|64k|128k|256k|snowball|reasoning|rag|coding_long/.test(joined)) {
      return ["long_context_reasoning", "检测到长上下文/思考型负载，推荐「长上下文 / 思考」并解除 2000ms TTFT 硬编码限制。"];
    }
    if (/batch|offline|throughput|concurrency_sweep|heavy_tail|saturation|max_capacity/.test(joined)) {
      return ["throughput_first", "检测到高并发吞吐/压测扫描负载，推荐「高吞吐成本优先」聚焦单卡吞吐与显存边际。"];
    }
    return ["interactive_chat", "默认推荐「实时对话交互」，平衡单卡吞吐、首字 TTFT 与生成 TPOT。"];
  }

  async function ensurePresetsLoaded() {
    if (_state.presetsLoaded || typeof fetchJson !== "function") return _state.presets;
    if (typeof getToken === "function" && !getToken()) return _state.presets;
    try {
      const res = await fetchJson("/v1/scoring-presets");
      if (res && Array.isArray(res.presets) && res.presets.length) {
        _state.presets = res.presets;
        _state.presetsLoaded = true;
      }
    } catch (_) {
      // Fallback preset catalog remains active offline or during tests.
    }
    return _state.presets;
  }

  function _applyWizPreset(pid, manual) {
    const p = _getPreset(pid);
    _state.wizPresetId = p.preset_id;
    _state.wizManual = Boolean(manual);
    _state.wizWeights = _syncWeightsFromPreset(p);
    _state.wizTtft = p.goodput_slo_ttft_p95_ms;
    _state.wizTpot = p.goodput_slo_tpot_p95_ms;
  }

  function resetWizardScoringPolicy(studyUi, atoms) {
    const [recId, reason] = recommendPreset(atoms || ["baseline_smoke"]);
    _state.wizRecReason = reason;
    _applyWizPreset(recId, false);
    renderWizardScoringSection(studyUi);
  }

  function onAtomsChanged(atoms, studyUi) {
    const [recId, reason] = recommendPreset(atoms || []);
    _state.wizRecReason = reason;
    if (!_state.wizManual && recId !== _state.wizPresetId) {
      _applyWizPreset(recId, false);
    }
    renderWizardScoringSection(studyUi);
  }

  function renderWizardScoringSection(studyUi) {
    const host = _byId("sc-scoring-section");
    if (!host) return;
    const atoms = typeof document !== "undefined" && document.querySelectorAll
      ? Array.from(document.querySelectorAll("#sc-atoms .study-chip.is-selected")).map((c) => c.dataset.atom).filter(Boolean)
      : [];
    const [recId] = recommendPreset(atoms.length ? atoms : ["baseline_smoke"]);
    const cur = _getPreset(_state.wizPresetId);
    const normW = _normalizeWeights(_state.wizWeights);
    const cards = _state.presets.map((p) => {
      const active = p.preset_id === cur.preset_id;
      const isRec = p.preset_id === recId;
      const sloTxt = p.mode === "strict_pareto"
        ? "旧版红黄绿门禁"
        : ((p.goodput_slo_ttft_p95_ms == null ? "TTFT 诊断" : ("TTFT ≤ " + p.goodput_slo_ttft_p95_ms + "ms")) + " · TPOT ≤ " + (p.goodput_slo_tpot_p95_ms ?? "—") + "ms");
      return '<button type="button" class="sc-v2-preset-card' + (active ? " is-active" : "") + '" data-sc-wiz-preset="' + _esc(p.preset_id) + '" aria-pressed="' + (active ? "true" : "false") + '">' +
        '<div class="sc-v2-preset-top"><strong>' + _esc(p.name) + '</strong>' + (isRec ? '<span class="sc-v2-rec-tag">推荐</span>' : '') + '</div>' +
        '<span class="sc-v2-preset-desc">' + _esc(p.description) + '</span>' +
        '<span class="sc-v2-preset-slo">' + _esc(sloTxt) + '</span></button>';
    }).join("");

    const activeDims = (cur.dimensions || []).filter((d) => (d.weight || 0) > 0);
    const slidersHtml = cur.mode === "strict_pareto"
      ? '<p class="study-muted">「严苛帕累托」不做标量权重加权，完整复用历史默认 GuardrailPolicy。</p>'
      : ('<div class="sc-v2-sliders">' + activeDims.map((d) => {
          const val = Number(_state.wizWeights[d.metric] ?? d.weight);
          const pct = normW[d.metric] ?? Math.round(val);
          return '<label class="sc-v2-slider-row"><span>' + _esc(d.label) + '</span>' +
            '<input type="range" min="0" max="100" step="5" value="' + val + '" data-sc-wiz-weight="' + _esc(d.metric) + '" />' +
            '<strong data-sc-wiz-wlbl="' + _esc(d.metric) + '">' + pct + '%</strong></label>';
        }).join("") + '</div>' +
        '<div class="sc-v2-slo-inputs">' +
          '<label class="study-inline-field"><span>Goodput TTFT P95 上限 (ms，空=不限)</span><input id="sc-wiz-ttft" type="number" min="100" max="120000" step="100" value="' + (_state.wizTtft == null ? "" : _esc(_state.wizTtft)) + '" placeholder="不限" /></label>' +
          '<label class="study-inline-field"><span>Goodput TPOT P95 上限 (ms)</span><input id="sc-wiz-tpot" type="number" min="5" max="10000" step="5" value="' + (_state.wizTpot == null ? "" : _esc(_state.wizTpot)) + '" /></label>' +
        '</div>');

    host.innerHTML =
      '<div class="sc-v2-wiz-head"><div><span class="sc-v2-eyebrow">打分策略 · Scorecard v2</span><strong>' + _esc(cur.name) + '</strong></div>' +
        '<span class="sc-v2-lock-hint">' + _ico("shield-check") + ' 启动时固化 scoring_policy_sha256，事后仅限沙盒试算</span></div>' +
      '<div class="sc-v2-rec-banner">' + _ico("spark") + '<span>' + _esc(_state.wizRecReason) + '</span></div>' +
      '<div class="sc-v2-preset-grid">' + cards + '</div>' +
      '<details class="sc-v2-wiz-details"><summary><span>微调维度权重与 SLO 阈值（L2）</span><span class="study-muted">' + (cur.mode === "strict_pareto" ? "兼容模式" : "自动归一化至 100%") + '</span></summary>' +
        '<div class="sc-v2-wiz-details-body">' + slidersHtml + '</div></details>';
    void studyUi;
  }

  function buildScoringPolicyFromWizard() {
    const cur = _getPreset(_state.wizPresetId);
    if (cur.mode === "strict_pareto") return { preset_id: "strict_pareto", mode: "strict_pareto" };
    const normW = _normalizeWeights(_state.wizWeights);
    const out = { preset_id: cur.preset_id, weights: normW };
    const ttftRaw = _byId("sc-wiz-ttft") ? _byId("sc-wiz-ttft").value.trim() : (_state.wizTtft == null ? "" : String(_state.wizTtft));
    const tpotRaw = _byId("sc-wiz-tpot") ? _byId("sc-wiz-tpot").value.trim() : (_state.wizTpot == null ? "" : String(_state.wizTpot));
    out.goodput_slo_ttft_p95_ms = ttftRaw === "" ? null : Number(ttftRaw);
    if (tpotRaw !== "") out.goodput_slo_tpot_p95_ms = Number(tpotRaw);
    return out;
  }

  function isV2Card(card) {
    return Boolean(card && (card.scoring_summary || card.scoring_policy));
  }

  function _initSimFromCard(card) {
    const pol = (card && card.scoring_policy) || _getPreset("interactive_chat");
    _state.simPresetId = pol.preset_id || "interactive_chat";
    _state.simWeights = _syncWeightsFromPreset(pol.dimensions && pol.dimensions.length ? pol : _getPreset(_state.simPresetId));
    _state.simTtft = pol.goodput_slo_ttft_p95_ms ?? null;
    _state.simTpot = pol.goodput_slo_tpot_p95_ms ?? null;
    _state.simBasis = ((card && card.verdict_detail && card.verdict_detail.scoring_metric_basis) || "full_span");
    _state.simErr = "";
  }

  function renderScorecardV2HeroHtml(card, study, opts) {
    const activeCard = (_state.simCard && !((opts || {}).readonlyMirror)) ? _state.simCard : card;
    if (!activeCard || !(activeCard.rows || []).length) return "";
    const sum = activeCard.scoring_summary || {};
    const decision = String(sum.decision || activeCard.final_verdict || "PENDING");
    const [dLbl, dTone] = DECISION_META[decision] || [decision, "info"];
    const grade = String(sum.evidence_grade || "EXPLORATORY");
    const [gLbl, gTone] = GRADE_META[grade] || [grade, "info"];
    const rows = activeCard.rows || [];
    const baseRow = rows.find((r) => r.arm_id === activeCard.baseline_arm_id) || rows[0];
    const topRow = (sum.winner_arm_id && rows.find((r) => r.arm_id === sum.winner_arm_id)) || rows.find((r) => r.utility_rank === 1) || baseRow;
    const isSim = Boolean(activeCard.is_simulation);
    const readonly = Boolean(opts && opts.readonlyMirror);

    const simBanner = isSim
      ? '<div class="sc-v2-sim-banner" role="status">' +
          '<div>' + _ico("alert") + ' <strong>沙盒试算视角 · 不覆盖正式锁定结论</strong>' +
          '<span>（正式裁决：' + _esc((DECISION_META[activeCard.locked_decision] || [activeCard.locked_decision || "—"])[0]) + '）</span></div>' +
          '<button type="button" class="btn btn--secondary btn--small" data-sc-reset-sandbox="1">恢复锁定规则</button></div>'
      : "";

    const scoreLine = (topRow && topRow.utility_score != null && baseRow && baseRow.utility_score != null)
      ? ('<span class="sc-v2-hero-score"><strong>' + _esc(Number(topRow.utility_score).toFixed(1)) + '</strong>' +
          '<small>vs 基线 ' + _esc(Number(baseRow.utility_score).toFixed(1)) + ' · Δ' + (Number(topRow.utility_delta || 0) >= 0 ? "+" : "") + _esc(Number(topRow.utility_delta || 0).toFixed(1)) + '</small></span>')
      : "";
    const multTag = sum.multiplicity_correction === "holm_bonferroni"
      ? '<span class="study-ci-pill">Holm-Bonferroni 校正</span>'
      : "";
    const gains = Array.isArray(sum.gains) ? sum.gains.map((x) => '<span class="sc-v2-fact is-gain">' + _esc(x) + '</span>').join("") : "";
    const trades = Array.isArray(sum.tradeoffs) ? sum.tradeoffs.map((x) => '<span class="sc-v2-fact is-trade">' + _esc(x) + '</span>').join("") : "";
    const topP = topRow && topRow.p_holm != null ? ('<span class="study-ci-pill">Holm p=' + _esc(Number(topRow.p_holm).toFixed(3)) + '</span>') : "";

    let cta = "";
    if (!readonly) {
      if (decision === "EXPLORATORY_LEAD") {
        cta = '<button class="btn btn--primary btn--small" type="button" data-sc-rerun-3="1">' + _ico("refresh") + ' <span>一键补跑至 3 轮验证 95% CI</span></button>';
      } else {
        cta = '<button class="btn btn--primary btn--small" type="button" data-study-export="1">' + _ico("download") + ' <span>导出离线对比镜像</span></button>';
      }
    }

    return simBanner +
      '<div class="sc-v2-hero" data-tone="' + _esc(dTone) + '">' +
        '<div class="sc-v2-hero-main">' +
          '<div class="sc-v2-hero-badges">' +
            '<span class="sc-v2-decision-pill" data-tone="' + _esc(dTone) + '">' + _esc(dLbl) + '</span>' +
            '<span class="status-pill" data-tone="' + _esc(gTone) + '">' + _esc(gLbl) + '</span>' +
            multTag + topP +
          '</div>' +
          '<p class="sc-v2-hero-rationale">' + _esc(sum.rationale || (activeCard.verdict_detail && activeCard.verdict_detail.rationale) || "") + '</p>' +
          ((gains || trades) ? ('<div class="sc-v2-facts">' + gains + trades + '</div>') : "") +
        '</div>' +
        '<div class="sc-v2-hero-side">' + scoreLine + cta + '</div>' +
      '</div>';
    void study;
  }

  function renderPolicyBarAndSandboxHtml(card, study, opts) {
    const readonly = Boolean(opts && opts.readonlyMirror);
    const activeCard = (_state.simCard && !readonly) ? _state.simCard : card;
    if (!activeCard) return "";
    const pol = activeCard.scoring_policy || (card && card.scoring_policy) || _getPreset("strict_pareto");
    const lockedPol = (card && card.scoring_policy) || pol;
    const sha = String(lockedPol.policy_sha256 || "").slice(0, 8);
    const sloParts = [];
    if (pol.mode === "strict_pareto") sloParts.push("旧版默认门禁");
    else {
      sloParts.push(pol.goodput_slo_ttft_p95_ms == null ? "TTFT 仅诊断" : ("TTFT ≤ " + pol.goodput_slo_ttft_p95_ms + "ms"));
      sloParts.push("TPOT ≤ " + (pol.goodput_slo_tpot_p95_ms ?? "—") + "ms");
      if (Number(pol.max_error_rate || 0) > 0) sloParts.push("错误率 ≤ " + (Number(pol.max_error_rate) * 100).toFixed(2) + "%");
    }
    const barRight = readonly
      ? '<span class="study-ci-pill">离线镜像只读锁定</span>'
      : ('<button type="button" class="btn btn--secondary btn--small" data-sc-toggle-sandbox="1" aria-expanded="' + (_state.sandboxOpen ? "true" : "false") + '">' +
          _ico("sliders") + ' <span>' + (_state.sandboxOpen ? "收起试算抽屉" : "调整规则 / What-If 试算") + '</span></button>');

    let drawer = "";
    if (!readonly && _state.sandboxOpen) {
      const simPreset = _getPreset(_state.simPresetId || pol.preset_id || "interactive_chat");
      const normW = _normalizeWeights(_state.simWeights);
      const presetBtns = _state.presets.map((p) =>
        '<button type="button" class="sc-v2-chip' + (p.preset_id === simPreset.preset_id ? " is-active" : "") + '" data-sc-sim-preset="' + _esc(p.preset_id) + '">' + _esc(p.name) + '</button>'
      ).join("");
      const dims = (simPreset.dimensions || []).filter((d) => (d.weight || 0) > 0);
      const sliders = simPreset.mode === "strict_pareto"
        ? '<p class="study-muted">严苛帕累托兼容模式不使用标量权重。</p>'
        : ('<div class="sc-v2-sliders sc-v2-sliders--compact">' + dims.map((d) => {
            const val = Number(_state.simWeights[d.metric] ?? d.weight);
            const pct = normW[d.metric] ?? Math.round(val);
            return '<label class="sc-v2-slider-row"><span>' + _esc(d.label) + '</span>' +
              '<input type="range" min="0" max="100" step="5" value="' + val + '" data-sc-sim-weight="' + _esc(d.metric) + '" />' +
              '<strong data-sc-sim-wlbl="' + _esc(d.metric) + '">' + pct + '%</strong></label>';
          }).join("") + '</div>');
      const rankDiff = (_state.simCard && Array.isArray(_state.simCard.rank_diff)) ? _state.simCard.rank_diff : [];
      const rankStrip = rankDiff.length
        ? ('<div class="sc-v2-rank-diff"><span>实时排名变化</span>' + rankDiff.map((rd) => {
            const cls = rd.delta > 0 ? "is-up" : (rd.delta < 0 ? "is-down" : "is-flat");
            const arrow = rd.delta > 0 ? ("▲+" + rd.delta) : (rd.delta < 0 ? ("▼" + rd.delta) : "—");
            return '<span class="sc-v2-rank-chip ' + cls + '"><strong>' + _esc(rd.label) + '</strong> ' + _esc(rd.locked_rank ?? "—") + ' → ' + _esc(rd.simulated_rank ?? "—") + ' (' + arrow + ')</span>';
          }).join("") + '</div>')
        : "";
      drawer = '<div class="sc-v2-sandbox">' +
        '<div class="sc-v2-sandbox-head"><strong>What-If 实时试算沙盒</strong><span class="study-muted">仅只读重算，绝不改写数据库锁定结论</span>' +
          '<button type="button" class="btn btn--ghost btn--small" data-sc-reset-sandbox="1">恢复锁定规则</button></div>' +
        '<div class="sc-v2-chip-row">' + presetBtns + '</div>' +
        sliders +
        '<div class="sc-v2-slo-inputs">' +
          '<label class="study-inline-field"><span>TTFT 上限 (ms)</span><input type="number" min="100" max="120000" step="100" data-sc-sim-ttft value="' + (_state.simTtft == null ? "" : _esc(_state.simTtft)) + '" placeholder="不限" /></label>' +
          '<label class="study-inline-field"><span>TPOT 上限 (ms)</span><input type="number" min="5" max="10000" step="5" data-sc-sim-tpot value="' + (_state.simTpot == null ? "" : _esc(_state.simTpot)) + '" /></label>' +
          '<label class="study-inline-field"><span>指标口径</span><select data-sc-sim-basis><option value="full_span"' + (_state.simBasis === "full_span" ? " selected" : "") + '>全跨度 full_span</option><option value="steady_state"' + (_state.simBasis === "steady_state" ? " selected" : "") + '>稳态窗 steady_state</option></select></label>' +
          (_state.simBusy ? '<span class="study-ci-pill">试算中…</span>' : "") +
        '</div>' +
        (_state.simErr ? ('<div class="study-muted" style="color:var(--danger);">' + _esc(_state.simErr) + '</div>') : "") +
        rankStrip +
      '</div>';
    }

    return '<div class="sc-v2-policy-bar">' +
      '<div class="sc-v2-policy-meta">' +
        _ico(activeCard.is_simulation ? "spark" : "shield-check") +
        '<strong>' + _esc(pol.name || pol.preset_id) + '</strong>' +
        '<span class="sc-v2-sha">' + (activeCard.is_simulation ? "沙盒试算" : ("已锁定 · sha256:" + _esc(sha || "legacy"))) + '</span>' +
        '<span class="study-muted">' + _esc(sloParts.join(" · ")) + '</span>' +
      '</div>' + barRight + '</div>' + drawer;
    void study;
  }

  function _renderStackedBarHtml(row) {
    const score = Number(row.utility_score ?? 60);
    const brs = Array.isArray(row.score_breakdown) ? row.score_breakdown : [];
    const segs = brs.filter((b) => Number(b.contribution || 0) > 0).map((b) => {
      const col = DIM_COLORS[b.metric] || "var(--accent)";
      const tip = b.label + "：原始 " + (b.raw_score ?? "—") + " 分 × " + b.weight_pct + "% = +" + b.contribution + " pt";
      return '<span class="sc-v2-seg" style="width:' + Math.max(1, Number(b.contribution)).toFixed(2) + '%;background:' + col + '" title="' + _esc(tip) + '"></span>';
    }).join("");
    const dVal = Number(row.utility_delta || 0);
    const dTxt = row.utility_delta == null || Math.abs(dVal) < 0.05 ? "基线" : ((dVal > 0 ? "+" : "") + dVal.toFixed(1));
    return '<div class="sc-v2-score-cell"><div class="sc-v2-score-top"><strong>' + score.toFixed(1) + '</strong><span class="sc-v2-delta ' + (dVal > 0.05 ? "is-pos" : (dVal < -0.05 ? "is-neg" : "is-flat")) + '">' + _esc(dTxt) + '</span></div>' +
      '<div class="sc-v2-stack-track" aria-label="综合分堆叠贡献条">' + segs + '</div></div>';
  }

  function renderScorecardV2TableHtml(card, opts) {
    const activeCard = (_state.simCard && !(opts && opts.readonlyMirror)) ? _state.simCard : card;
    if (!activeCard) return "";
    const rows = activeCard.rows || [];
    const sum = activeCard.scoring_summary || {};
    const breakdownAtoms = Array.isArray(activeCard.per_atom_breakdown) ? activeCard.per_atom_breakdown : [];
    const defaultExpandId = sum.winner_arm_id || (rows.find((r) => r.arm_id !== activeCard.baseline_arm_id && r.utility_rank === 1) || {}).arm_id || "";
    const legendItems = [];
    const seenM = new Set();
    rows.forEach((r) => (r.score_breakdown || []).forEach((b) => {
      if (b.raw_score != null && !seenM.has(b.metric)) { seenM.add(b.metric); legendItems.push('<span><i style="background:' + (DIM_COLORS[b.metric] || "var(--accent)") + '"></i>' + _esc(b.label) + '</span>'); }
    }));

    const rowsHtml = rows.map((row) => {
      const m = row.metrics || {};
      const gp = m.goodput_tok_s_per_gpu != null ? Number(m.goodput_tok_s_per_gpu).toFixed(1) : (m.agg_output_tps != null ? Number(m.agg_output_tps).toFixed(1) : "—");
      const ttft = m.ttft_p95_ms == null ? "—" : Number(m.ttft_p95_ms).toFixed(1);
      const tpotRaw = m.s2b_tpot_p95_ms == null ? m.tpot_p95_ms : m.s2b_tpot_p95_ms;
      const tpot = tpotRaw == null ? "—" : Number(tpotRaw).toFixed(1);
      const v = row.verdict || "PENDING";
      const pTxt = row.p_holm != null ? ("p=" + Number(row.p_holm).toFixed(3) + (row.holm_significant ? " *" : "")) : (row.role === "control" ? "锚点 60" : ("n=" + (row.replicas || 1)));
      const ciTxt = Array.isArray(row.utility_delta_ci) ? (" [" + row.utility_delta_ci[0].toFixed(1) + ", " + row.utility_delta_ci[1].toFixed(1) + "]") : "";
      const checks = Array.isArray(row.guardrail_checks) ? row.guardrail_checks : [];
      const passCnt = checks.filter((c) => c.passed).length;
      const gateTxt = checks.length ? (passCnt + "/" + checks.length + " 通过") : "—";
      const detailId = "arm-det-" + String(row.arm_id || row.label || "").replace(/[^a-zA-Z0-9_-]/g, "");
      const brs = Array.isArray(row.score_breakdown) ? row.score_breakdown : [];
      const openDef = row.arm_id === defaultExpandId;
      const isWin = row.arm_id === sum.winner_arm_id || (v === "PASS_GREEN" && row.utility_rank === 1);
      const armAtoms = breakdownAtoms.filter((b) => b.arm_id === row.arm_id);

      const detContent =
        (brs.length ? ('<div class="sc-v2-breakdown-wrap"><div class="sc-v2-subhead">逐项得分拆解（基线锚点 = 60.0 · 无秩反转映射）</div>' +
          '<table class="study-table sc-v2-bd-table"><thead><tr><th>维度</th><th>实测</th><th>基线</th><th>单项分</th><th>权重</th><th>加权贡献</th><th>SLO / 扣分</th></tr></thead><tbody>' +
          brs.map((b) => '<tr><td>' + _esc(b.label) + '</td><td class="study-num">' + (b.observed == null ? "—" : _esc(Number(b.observed).toFixed(b.unit === "ratio" ? 3 : 1))) + '</td>' +
            '<td class="study-num">' + (b.baseline == null ? "—" : _esc(Number(b.baseline).toFixed(b.unit === "ratio" ? 3 : 1))) + '</td>' +
            '<td class="study-num">' + (b.raw_score == null ? "未测" : _esc(Number(b.raw_score).toFixed(1))) + '</td>' +
            '<td class="study-num">' + _esc(b.weight_pct) + '%</td>' +
            '<td class="study-num">+' + _esc(Number(b.contribution || 0).toFixed(2)) + '</td>' +
            '<td><span class="sc-v2-slo-tag is-' + _esc(String(b.slo_status || "NA").toLowerCase()) + '">' + _esc(SLO_ZH[b.slo_status] || b.slo_status) + '</span>' + (b.penalty > 0 ? (' -' + _esc(b.penalty) + 'pt') : "") + '</td></tr>').join("") +
          '</tbody></table></div>') : "") +
        (checks.length ? ('<div class="study-check-list">' + checks.map((c) =>
          '<div class="study-check-item" data-ok="' + (c.passed ? "true" : "false") + '"><span class="study-check-ico">' + _ico(c.passed ? "check" : "alert") + '</span><div><strong>' + _esc(c.label || c.code) + '</strong> · 实测 ' + _esc(c.observed) + '（阈值 ' + _esc(c.threshold) + '）</div></div>').join("") + '</div>') : "") +
        (armAtoms.length ? ('<div class="study-table-wrap"><table class="study-table"><thead><tr><th>评测阶段</th><th>吞吐</th><th>TTFT P95 (ms)</th><th>TPOT P95 (ms)</th><th>错误率</th></tr></thead><tbody>' +
          armAtoms.map((ba) => '<tr><td>' + _esc(ba.atom_title || ba.stage_label || ba.stage_name) + '</td><td>' + _esc(ba.goodput_tok_s_per_gpu == null ? "—" : Number(ba.goodput_tok_s_per_gpu).toFixed(1)) + '</td><td>' + _esc(ba.ttft_p95_ms == null ? "—" : Number(ba.ttft_p95_ms).toFixed(1)) + '</td><td>' + _esc(ba.tpot_p95_ms == null ? "—" : Number(ba.tpot_p95_ms).toFixed(1)) + '</td><td>' + _esc(ba.error_rate == null ? "—" : (Number(ba.error_rate) * 100).toFixed(2) + "%") + '</td></tr>').join("") + '</tbody></table></div>') : "");

      return '<tr class="' + (isWin ? "is-winner" : "") + '" data-arm-id="' + _esc(row.arm_id || row.label) + '">' +
        '<td><strong>' + _esc(row.label || row.arm_id) + '</strong> <button type="button" class="btn btn--ghost study-detail-expand-btn" data-toggle-detail="' + _esc(detailId) + '">拆解 ▾</button></td>' +
        '<td>' + _esc(ROLE_ZH[row.role] || row.role || "—") + '</td>' +
        '<td><span class="study-verdict study-verdict-' + _esc(v) + '">' + _esc(VERDICT_ZH[v] || v) + '</span></td>' +
        '<td>' + _renderStackedBarHtml(row) + '</td>' +
        '<td class="study-num">' + _esc(gp) + '</td>' +
        '<td class="study-num">' + _esc(ttft) + '</td>' +
        '<td class="study-num">' + _esc(tpot) + '</td>' +
        '<td><span class="study-ci-pill">' + _esc(pTxt + ciTxt) + '</span></td>' +
        '<td>' + _esc(gateTxt) + '</td></tr>' +
        '<tr class="study-arm-detail-row" id="' + _esc(detailId) + '"' + (openDef ? "" : " hidden") + '><td colspan="9">' + detContent + '</td></tr>';
    }).join("");

    return (legendItems.length ? ('<div class="sc-v2-legend">' + legendItems.join("") + '</div>') : "") +
      '<div class="study-table-wrap" role="region" tabindex="0" aria-label="Scorecard v2 综合分对比表">' +
      '<table class="study-table sc-v2-table"><thead><tr><th>方案臂</th><th>角色</th><th>判定</th><th>综合分 <small>基线 = 60.0</small></th><th>吞吐 <small>tok/s/GPU</small></th><th>TTFT <small>P95 ms</small></th><th>TPOT <small>P95 ms</small></th><th>Holm p / 95% CI</th><th>护栏</th></tr></thead><tbody>' +
      (rowsHtml || '<tr><td colspan="9">暂无方案臂数据</td></tr>') + '</tbody></table></div>';
  }

  function resetSandbox() {
    if (_state.simTimer) { clearTimeout(_state.simTimer); _state.simTimer = 0; }
    _state.sandboxOpen = false;
    _state.simCard = null;
    _state.simErr = "";
    _state.simBusy = false;
  }

  function _scheduleSim(studyUi, callbacks) {
    if (_state.simTimer) clearTimeout(_state.simTimer);
    _state.simTimer = setTimeout(() => {
      _state.simTimer = 0;
      const cur = _getPreset(_state.simPresetId || "interactive_chat");
      const policy = cur.mode === "strict_pareto"
        ? { preset_id: "strict_pareto", mode: "strict_pareto" }
        : {
            preset_id: cur.preset_id,
            weights: _normalizeWeights(_state.simWeights),
            goodput_slo_ttft_p95_ms: _state.simTtft,
            goodput_slo_tpot_p95_ms: _state.simTpot,
          };
      _state.simBusy = true;
      _state.simErr = "";
      if (callbacks && typeof callbacks.rerender === "function") callbacks.rerender();
      if (callbacks && typeof callbacks.simulate === "function") {
        Promise.resolve(callbacks.simulate({ scoring_policy: policy, scoring_metric_basis: _state.simBasis }))
          .then((res) => { _state.simCard = res; _state.simBusy = false; _state.simErr = ""; if (callbacks.rerender) callbacks.rerender(); })
          .catch((err) => { _state.simBusy = false; _state.simErr = "试算失败：" + ((err && err.message) || err); if (callbacks.rerender) callbacks.rerender(); });
      }
    }, 180);
  }

  function wireEvents(studyUi, callbacks) {
    const wiz = _byId("sc-scoring-section");
    if (wiz && !wiz.dataset.scWizWired) {
      wiz.dataset.scWizWired = "1";
      wiz.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-sc-wiz-preset]");
        if (!btn) return;
        _applyWizPreset(btn.dataset.scWizPreset, true);
        renderWizardScoringSection(studyUi);
      });
      wiz.addEventListener("input", (e) => {
        const m = e.target.dataset && e.target.dataset.scWizWeight;
        if (m) {
          _state.wizWeights[m] = Number(e.target.value);
          const norm = _normalizeWeights(_state.wizWeights);
          Object.entries(norm).forEach(([k, v]) => { const lbl = wiz.querySelector('[data-sc-wiz-wlbl="' + k + '"]'); if (lbl) lbl.textContent = v + "%"; });
          return;
        }
        if (e.target.id === "sc-wiz-ttft") _state.wizTtft = e.target.value.trim() === "" ? null : Number(e.target.value);
        if (e.target.id === "sc-wiz-tpot") _state.wizTpot = e.target.value.trim() === "" ? null : Number(e.target.value);
      });
    }
    const view = _byId("view-studies");
    if (view && !view.dataset.scV2Wired) {
      view.dataset.scV2Wired = "1";
      if (typeof getToken === "function" && getToken()) ensurePresetsLoaded();
      view.addEventListener("click", (e) => {
        if (e.target.closest("[data-sc-toggle-sandbox]")) {
          _state.sandboxOpen = !_state.sandboxOpen;
          if (_state.sandboxOpen && !_state.simCard) _initSimFromCard(studyUi.scorecard);
          if (callbacks && callbacks.rerender) callbacks.rerender();
          return;
        }
        if (e.target.closest("[data-sc-reset-sandbox]")) {
          resetSandbox();
          if (callbacks && callbacks.rerender) callbacks.rerender();
          return;
        }
        if (e.target.closest("[data-sc-rerun-3]")) {
          if (callbacks && callbacks.rerunThreeReps) callbacks.rerunThreeReps();
          return;
        }
        const sp = e.target.closest("[data-sc-sim-preset]");
        if (sp) {
          const p = _getPreset(sp.dataset.scSimPreset);
          _state.simPresetId = p.preset_id;
          _state.simWeights = _syncWeightsFromPreset(p);
          _state.simTtft = p.goodput_slo_ttft_p95_ms ?? null;
          _state.simTpot = p.goodput_slo_tpot_p95_ms ?? null;
          if (callbacks && callbacks.rerender) callbacks.rerender();
          _scheduleSim(studyUi, callbacks);
        }
      });
      view.addEventListener("input", (e) => {
        const m = e.target.dataset && e.target.dataset.scSimWeight;
        if (m) {
          _state.simWeights[m] = Number(e.target.value);
          const norm = _normalizeWeights(_state.simWeights);
          Object.entries(norm).forEach(([k, v]) => { const lbl = view.querySelector('[data-sc-sim-wlbl="' + k + '"]'); if (lbl) lbl.textContent = v + "%"; });
          _scheduleSim(studyUi, callbacks);
          return;
        }
        if (e.target.hasAttribute("data-sc-sim-ttft")) {
          _state.simTtft = e.target.value.trim() === "" ? null : Number(e.target.value);
          _scheduleSim(studyUi, callbacks);
        } else if (e.target.hasAttribute("data-sc-sim-tpot")) {
          _state.simTpot = e.target.value.trim() === "" ? null : Number(e.target.value);
          _scheduleSim(studyUi, callbacks);
        }
      });
      view.addEventListener("change", (e) => {
        if (e.target.hasAttribute("data-sc-sim-basis")) {
          _state.simBasis = e.target.value;
          _scheduleSim(studyUi, callbacks);
        }
      });
    }
  }

  globalScope.InferBenchStudyScoring = {
    FALLBACK_PRESETS, DECISION_META, GRADE_META,
    recommendPreset, ensurePresetsLoaded, resetWizardScoringPolicy, onAtomsChanged,
    renderWizardScoringSection, buildScoringPolicyFromWizard,
    isV2Card, renderScorecardV2HeroHtml, renderPolicyBarAndSandboxHtml, renderScorecardV2TableHtml,
    resetSandbox, wireEvents,
    getActiveSimCard: () => _state.simCard,
    _state,
  };
})(typeof globalThis !== "undefined" ? globalThis : window);
