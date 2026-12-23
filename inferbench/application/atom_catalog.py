"""Reuse-first Atomic Experiment Catalog & Composable Scenario Builder (Design v1.2).

Provides 13 high-value atomic experiments across 7 tuning dimensions and 5 pre-built
scenario recipes tailored for LLM inference optimization (with focus on long-horizon
coding agents). Supports `engine="auto"` resolution that prefers mature external
engines (`evalscope`, `sglang_bench`, `vllm_bench`) when available and gracefully
falls back to the zero-dependency built-in `httpx` runner.
"""

from __future__ import annotations

from dataclasses import replace as _replace
from typing import Any, Collection, Mapping, Sequence

from inferbench.application.atom_catalog_extended import (
    EXTENDED_ATOM_CATALOG,
    EXTENDED_ATOM_CATEGORIES,
    EXTENDED_SCENARIO_RECIPES,
)
from inferbench.application.engine_capabilities import ENGINE_CAPABILITY_MATRIX as ENGINE_CAPABILITY_MATRIX
from inferbench.application.engine_capabilities import AtomEngineCapability as AtomEngineCapability
from inferbench.application.engine_capabilities import EngineCapabilitySpec as EngineCapabilitySpec
from inferbench.application.engine_capabilities import EngineResolutionDecision as EngineResolutionDecision
from inferbench.application.engine_capabilities import build_atom_engine_matrix as build_atom_engine_matrix
from inferbench.application.engine_capabilities import (
    evaluate_atom_engine_capability as evaluate_atom_engine_capability,
)
from inferbench.application.engine_capabilities import resolve_atom_engine_decision
from inferbench.domain.models import (
    AtomSpec,
    AtomStageTemplate,
    LoadGenEngine,
    LoadMode,
    ScenarioRecipe,
)
from inferbench.domain.routing_classification import ATOM_ROUTING_SENSITIVITY

ATOM_CATEGORIES: dict[str, str] = {
    "preflight_health": "环境探测、探活与基准冒烟",
    "kv_cache": "前缀缓存与 KV 复用",
    "long_horizon_coding": "长程编码与多轮工具调用",
    "decode_accel": "投机解码与解码加速",
    "long_context": "长上下文与 P/D 干扰",
    "slo_capacity": "SLO Goodput 与容量边界",
    "quality_gate": "结构化输出与统一智能门禁",
    "trace_replay": "真实重尾 Trace 回放",
    **EXTENDED_ATOM_CATEGORIES,
}

ATOM_CATALOG: dict[str, AtomSpec] = {
    "env_probe_and_liveness": AtomSpec(
        atom_id="env_probe_and_liveness",
        category="preflight_health",
        title="环境探测与探活 (Env Probe & Liveness)",
        purpose="零压测副作用校验目标节点 Agent 存活、监听端口 /v1/models 探活、HBM/RAM 基线遥测及可选 S0 启动参数快照。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("NodeAgentService", "S0Auditor", "HygonCollector/AscendCollector"),
        primary_metrics=("agent_healthy", "live_models", "hbm_peak_pct", "ram_peak_pct"),
        tuning_knobs=("target_port", "collect_preflight", "metrics_urls"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="env_probe",
                profile="env_probe",
                concurrency=1,
                num_requests=1,
                prompt_tokens=0,
                max_tokens=0,
                estimated_duration_sec=15,
                extra_params={"probe_models": True, "collect_preflight": False},
            ),
        ),
    ),
    "baseline_smoke": AtomSpec(
        atom_id="baseline_smoke",
        category="preflight_health",
        title="基准冒烟测试 (Baseline Smoke)",
        purpose="低并发短请求快速确认端到端推理通路、TTFT/TPOT 基线、SSE 流式首字与非空正文输出。",
        preferred_engines=("evalscope", "httpx"),
        fallback_engine="httpx",
        reuse_components=("EvalScopeAdapter", "SmokeProfile"),
        primary_metrics=("ok_count", "ttft_p50_ms", "tpot_p50_ms", "empty_content_count"),
        tuning_knobs=("concurrency", "num_requests", "max_tokens"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="baseline_smoke",
                profile="smoke",
                concurrency=2,
                num_requests=4,
                prompt_tokens=512,
                max_tokens=128,
                estimated_duration_sec=45,
            ),
        ),
    ),
    "prefix_cold_warm_pair": AtomSpec(
        atom_id="prefix_cold_warm_pair",
        category="kv_cache",
        title="前缀缓存冷热对拍 (Cold→Warm Prefix Pair)",
        purpose="在共享 16K 仓库代码前缀上严格执行 Cold→Warm 双阶段对拍，量化 Radix/APC 缓存命中率与 TTFT 加速比。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("PrefixColdWarmProfile", "PerfComparator"),
        primary_metrics=("ttft_cold_p95_ms", "ttft_warm_p95_ms", "cold_vs_warm_speedup", "cache_hit_rate"),
        tuning_knobs=("--enable-prefix-caching", "--radix-attention", "--mem-fraction-static"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="prefix_cold",
                profile="prefix_cold_warm",
                concurrency=2,
                num_requests=4,
                prompt_tokens=16384,
                max_tokens=128,
                estimated_duration_sec=90,
                extra_params={"phase": "cold", "shared_prefix_ratio": 0.85, "seed": 42},
            ),
            AtomStageTemplate(
                stage_suffix="prefix_warm",
                profile="prefix_cold_warm",
                concurrency=4,
                num_requests=8,
                prompt_tokens=16384,
                max_tokens=128,
                estimated_duration_sec=90,
                extra_params={"phase": "warm", "shared_prefix_ratio": 0.85, "seed": 42, "warmup_requests": 2},
            ),
        ),
    ),
    "prefix_ratio_matrix": AtomSpec(
        atom_id="prefix_ratio_matrix",
        category="kv_cache",
        title="前缀共享率矩阵 (0% / 50% / 85% Matrix)",
        purpose="对比 0%/50%/85% 不同共享前缀比例下的 TTFT P99 与吞吐弹性，验证 KV 缓存驱逐策略与路由粘性。",
        preferred_engines=("sglang_bench", "vllm_bench", "evalscope", "httpx"),
        fallback_engine="httpx",
        reuse_components=("SGLangBenchAdapter", "VLLMBenchAdapter", "PrefixRatioMatrixProfile"),
        primary_metrics=("ttft_p95_ms", "ttft_p99_ms", "cache_hit_rate", "agg_output_tps"),
        tuning_knobs=("shared_prefix_ratio", "--chunked-prefill-size", "--schedule-policy"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="prefix_r0",
                profile="prefix_ratio_matrix",
                concurrency=8,
                num_requests=16,
                prompt_tokens=8192,
                max_tokens=128,
                estimated_duration_sec=90,
                extra_params={"shared_prefix_ratio": 0.0},
            ),
            AtomStageTemplate(
                stage_suffix="prefix_r50",
                profile="prefix_ratio_matrix",
                concurrency=8,
                num_requests=16,
                prompt_tokens=8192,
                max_tokens=128,
                estimated_duration_sec=90,
                extra_params={"shared_prefix_ratio": 0.5},
            ),
            AtomStageTemplate(
                stage_suffix="prefix_r85",
                profile="prefix_ratio_matrix",
                concurrency=8,
                num_requests=16,
                prompt_tokens=8192,
                max_tokens=128,
                estimated_duration_sec=90,
                extra_params={"shared_prefix_ratio": 0.85},
            ),
        ),
    ),
    "coding_multiturn_session": AtomSpec(
        atom_id="coding_multiturn_session",
        category="long_horizon_coding",
        title="长程编码多轮会话 (Multi-Turn Coding Agent)",
        purpose="模拟多用户多轮递增上下文编码任务及工具执行停顿（tool_pause_ms），检测 KV 缓存逐出、retracted 抖动与尾延迟。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("CodingLongHorizonProfile", "HttpxAsyncLoadGen"),
        primary_metrics=("ttft_p95_ms", "tpot_p95_ms", "cache_hit_rate", "retracted_delta"),
        tuning_knobs=("turns_per_user", "tool_pause_ms", "--mem-fraction-static", "--max-running-requests"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="coding_multiturn",
                profile="coding_long_horizon",
                concurrency=6,
                num_requests=24,
                prompt_tokens=12288,
                max_tokens=384,
                estimated_duration_sec=180,
                extra_params={"turns_per_user": 4, "tool_pause_ms": 250},
            ),
        ),
    ),
    "coding_branching_tree": AtomSpec(
        atom_id="coding_branching_tree",
        category="long_horizon_coding",
        title="共享代码库树形分支 (Branching Repo Tree)",
        purpose="1 份 16K 仓库根上下文派生 K 条并行探索分支，专测 Radix/Tree-Prefix KV 复用效率与并行编辑延迟。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("CodingBranchingTreeProfile",),
        primary_metrics=("ttft_cold_p95_ms", "ttft_warm_p95_ms", "cold_vs_warm_speedup", "agg_output_tps"),
        tuning_knobs=("branch_factor", "branch_depth", "--radix-attention", "--enable-prefix-caching"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="coding_tree",
                profile="coding_branching_tree",
                concurrency=6,
                num_requests=12,
                prompt_tokens=16384,
                max_tokens=256,
                estimated_duration_sec=120,
                extra_params={"branch_factor": 4, "branch_depth": 2},
            ),
        ),
    ),
    "spec_decode_code_edit": AtomSpec(
        atom_id="spec_decode_code_edit",
        category="decode_accel",
        title="投机解码代码编辑阶梯 (Speculative Code-Edit Ladder)",
        purpose="在高可预测代码 diff/补全负载上扫描低→中并发阶梯，评估 MTP/EAGLE 投机解码单流加速与高并发退化拐点。",
        preferred_engines=("evalscope", "httpx"),
        fallback_engine="httpx",
        reuse_components=("EvalScopeAdapter", "SpecDecodeCodeEditProfile"),
        primary_metrics=("single_stream_tps", "tpot_p50_ms", "itl_p95_ms", "agg_output_tps"),
        tuning_knobs=("--speculative-algorithm", "--speculative-num-steps", "--speculative-disable-by-batch-size"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="spec_c1",
                profile="spec_decode_code_edit",
                concurrency=1,
                num_requests=4,
                prompt_tokens=4096,
                max_tokens=512,
                estimated_duration_sec=90,
            ),
            AtomStageTemplate(
                stage_suffix="spec_c8",
                profile="spec_decode_code_edit",
                concurrency=8,
                num_requests=16,
                prompt_tokens=4096,
                max_tokens=512,
                estimated_duration_sec=120,
            ),
            AtomStageTemplate(
                stage_suffix="spec_c16",
                profile="spec_decode_code_edit",
                concurrency=16,
                num_requests=32,
                prompt_tokens=4096,
                max_tokens=512,
                estimated_duration_sec=150,
            ),
        ),
    ),
    "prefill_decode_interference": AtomSpec(
        atom_id="prefill_decode_interference",
        category="long_context",
        title="Prefill/Decode 混合干扰 (P/D Interference)",
        purpose="背景流式 decode 与突发长 prompt prefill 双流并发，按 template_id 拆分度量背景流 ITL P99 抖动。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("PrefillDecodeInterferenceProfile", "PerfComparator"),
        primary_metrics=("bg_decode_itl_p95_ms", "burst_prefill_ttft_p95_ms", "tpot_p99_ms"),
        tuning_knobs=("--chunked-prefill-size", "--enable-chunked-prefill", "--max-num-batched-tokens"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="pd_interference",
                profile="prefill_decode_interference",
                concurrency=8,
                num_requests=16,
                prompt_tokens=24576,
                max_tokens=256,
                estimated_duration_sec=150,
                extra_params={"bg_prompt_tokens": 1024, "burst_prompt_tokens": 24576, "burst_ratio": 0.25},
            ),
        ),
    ),
    "context_length_ladder": AtomSpec(
        atom_id="context_length_ladder",
        category="long_context",
        title="上下文长度阶梯 (4K→16K→32K→64K)",
        purpose="逐级拉升上下文长度，观测 TTFT 非线性拐点、HBM 水位攀升与长程退化边界。",
        preferred_engines=("sglang_bench", "vllm_bench", "evalscope", "httpx"),
        fallback_engine="httpx",
        reuse_components=("SGLangBenchAdapter", "VLLMBenchAdapter", "LongContextProfile"),
        primary_metrics=("ttft_p95_ms", "tpot_p95_ms", "hbm_peak_pct", "retracted_delta"),
        tuning_knobs=("--context-length", "--chunked-prefill-size", "--kv-cache-dtype"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="ctx_4k",
                profile="long_context",
                concurrency=4,
                num_requests=8,
                prompt_tokens=4096,
                max_tokens=192,
                estimated_duration_sec=90,
            ),
            AtomStageTemplate(
                stage_suffix="ctx_16k",
                profile="long_context",
                concurrency=4,
                num_requests=8,
                prompt_tokens=16384,
                max_tokens=192,
                estimated_duration_sec=120,
            ),
            AtomStageTemplate(
                stage_suffix="ctx_32k",
                profile="long_context",
                concurrency=2,
                num_requests=4,
                prompt_tokens=32768,
                max_tokens=192,
                estimated_duration_sec=150,
            ),
            AtomStageTemplate(
                stage_suffix="ctx_64k",
                profile="long_context",
                concurrency=1,
                num_requests=2,
                prompt_tokens=65536,
                max_tokens=192,
                estimated_duration_sec=180,
            ),
        ),
    ),
    "goodput_concurrency_sweep": AtomSpec(
        atom_id="goodput_concurrency_sweep",
        category="slo_capacity",
        title="Goodput SLO 并发扫描 (Goodput Concurrency Sweep)",
        purpose="在目标 TTFT/TPOT SLO 约束下扫描并发梯度（或调用 EvalScope --sla-auto-tune / vLLM --goodput），定位最大合规吞吐。",
        preferred_engines=("evalscope", "vllm_bench", "httpx"),
        fallback_engine="httpx",
        reuse_components=("EvalScopeAdapter", "VLLMBenchAdapter", "PerfComparator"),
        primary_metrics=("goodput_rps", "slo_attainment_rate", "ttft_p95_ms", "tpot_p95_ms", "agg_output_tps"),
        tuning_knobs=("slo_ttft_ms", "slo_tpot_ms", "--max-running-requests", "--max-num-seqs"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="goodput_c4",
                profile="ab",
                concurrency=4,
                num_requests=12,
                prompt_tokens=4096,
                max_tokens=256,
                estimated_duration_sec=90,
                extra_params={"slo_ttft_ms": 2000.0, "slo_tpot_ms": 50.0, "goodput": "ttft:2000 tpot:50"},
            ),
            AtomStageTemplate(
                stage_suffix="goodput_c12",
                profile="ab",
                concurrency=12,
                num_requests=24,
                prompt_tokens=4096,
                max_tokens=256,
                estimated_duration_sec=120,
                extra_params={"slo_ttft_ms": 2000.0, "slo_tpot_ms": 50.0, "goodput": "ttft:2000 tpot:50"},
            ),
            AtomStageTemplate(
                stage_suffix="goodput_c24",
                profile="ab",
                concurrency=24,
                num_requests=48,
                prompt_tokens=4096,
                max_tokens=256,
                estimated_duration_sec=150,
                extra_params={"slo_ttft_ms": 2000.0, "slo_tpot_ms": 50.0, "goodput": "ttft:2000 tpot:50"},
            ),
        ),
    ),
    "tool_call_structured_gate": AtomSpec(
        atom_id="tool_call_structured_gate",
        category="quality_gate",
        title="结构化工具调用与 TP 质量门禁 (Tool-Call & TP Gate)",
        purpose="校验量化/投机/TP 切换后的 JSON Schema 工具调用合规性、思考标签零泄漏与非空有效正文输出。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("ToolCallGateProfile", "TPQualityProbeProfile", "TPQualityTriageEngine"),
        primary_metrics=("ok_count", "empty_content_count", "tag_leak_count", "finish_length_count"),
        tuning_knobs=("--tool-call-parser", "--reasoning-parser", "--quantization", "--tp-size"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="tool_call_gate",
                profile="tool_call_gate",
                concurrency=4,
                num_requests=8,
                prompt_tokens=2048,
                max_tokens=384,
                estimated_duration_sec=90,
            ),
        ),
    ),
    "intel_5d_eval": AtomSpec(
        atom_id="intel_5d_eval",
        category="quality_gate",
        title="综合智能题库评测（统一 500 题，默认 30 题分层抽样）",
        purpose=(
            "内置统一 500 题智能题库，按 8 个能力维度和 40 个类别归类；默认按 8 维分层运行 30 题，"
            "设置 num_requests=500 可运行全量题库。判分按能力维度、类别与难度输出 breakdown，"
            "并对代码题执行隐藏测试。"
        ),
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("IntelProfile", "IntelScorer"),
        primary_metrics=("intel_pass_rate", "ok_count", "empty_content_count", "tag_leak_count"),
        tuning_knobs=("--quantization", "--kv-cache-dtype", "--speculative-algorithm"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="intel_5d",
                profile="intel",
                concurrency=4,
                num_requests=30,
                prompt_tokens=2048,
                max_tokens=512,
                estimated_duration_sec=450,
            ),
        ),
    ),
    "heavy_tail_trace_replay": AtomSpec(
        atom_id="heavy_tail_trace_replay",
        category="trace_replay",
        title="重尾分布 Trace 回放 (Mooncake Heavy-Tail Replay)",
        purpose="按 90% 常规 / 8% 中长 / 2% 超长(>40K) 重尾分布与到达率回放真实生产请求，验证排队稳定性与 OOM 防线。",
        preferred_engines=("evalscope", "sglang_bench", "httpx"),
        fallback_engine="httpx",
        reuse_components=("EvalScopeAdapter", "SGLangBenchAdapter", "HeavyTailReplayProfile"),
        primary_metrics=("ttft_p95_ms", "ttft_p99_ms", "ttft_gt_120s_count", "hbm_peak_pct", "retracted_delta"),
        tuning_knobs=("request_rate", "--max-running-requests", "--chunked-prefill-size", "--mem-fraction-static"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="heavy_tail",
                profile="heavy_tail_replay",
                concurrency=10,
                num_requests=25,
                prompt_tokens=8192,
                max_tokens=256,
                estimated_duration_sec=180,
                extra_params={"request_rate": 2.0, "tail_prompt_tokens": 40960, "seed": 42},
            ),
        ),
    ),
    **EXTENDED_ATOM_CATALOG,
}

SCENARIO_RECIPES: dict[str, ScenarioRecipe] = {
    "quick_onboarding_check": ScenarioRecipe(
        recipe_id="quick_onboarding_check",
        title="新实例快速上线体检 (Quick Onboarding Check)",
        description="环境探测探活 → 基准冒烟 → 结构化工具调用门禁，3 分钟确认新部署服务可用且无格式退化。",
        atom_ids=("env_probe_and_liveness", "baseline_smoke", "tool_call_structured_gate"),
        target_use_case="新节点接入、发版后冒烟与日常巡检",
    ),
    "coding_agent_full_suite": ScenarioRecipe(
        recipe_id="coding_agent_full_suite",
        title="长程编码 Agent 全套调优验证 (Coding Agent Full Suite)",
        description="覆盖环境探活、冒烟、冷热前缀缓存对拍、多轮工具停顿会话、树形代码库分支、工具调用门禁与统一 500 题智能评测（默认 30 题分层抽样）。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "prefix_cold_warm_pair",
            "coding_multiturn_session",
            "coding_branching_tree",
            "tool_call_structured_gate",
            "intel_5d_eval",
        ),
        target_use_case="长程编码场景核心性能与质量验收",
    ),
    "speculative_rollout_gate": ScenarioRecipe(
        recipe_id="speculative_rollout_gate",
        title="投机解码上线门禁 (Speculative Rollout Gate)",
        description="验证 MTP/EAGLE 投机解码在代码编辑负载的加速收益与高并发退化拐点，同时守住工具调用与统一智能基线。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "spec_decode_code_edit",
            "tool_call_structured_gate",
            "intel_5d_eval",
        ),
        target_use_case="MTP / EAGLE-3 投机解码开关与 batch 阈值调优",
    ),
    "long_ctx_chunked_tuning": ScenarioRecipe(
        recipe_id="long_ctx_chunked_tuning",
        title="长上下文与 Chunked Prefill 调优 (Long-Context & Chunked Tuning)",
        description="逐级探测 4K→64K 上下文拐点、P/D 混合干扰与重尾回放，定位最佳 chunked-prefill-size 与显存水位。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "context_length_ladder",
            "prefill_decode_interference",
            "heavy_tail_trace_replay",
        ),
        target_use_case="长上下文防 OOM 与 Chunked Prefill 调参",
    ),
    "production_goodput_sizing": ScenarioRecipe(
        recipe_id="production_goodput_sizing",
        title="生产容量与 Goodput 定容 (Production Goodput Sizing)",
        description="结合前缀复用率矩阵、SLO Goodput 并发扫描与重尾 Trace 回放，测定单机最大合规并发与容量基线。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "prefix_ratio_matrix",
            "goodput_concurrency_sweep",
            "heavy_tail_trace_replay",
        ),
        target_use_case="集群扩容定容与 SLA 并发上限标定",
    ),
    **EXTENDED_SCENARIO_RECIPES,
}

ATOM_CATALOG = {
    _aid: _replace(_spec, routing_sensitivity=ATOM_ROUTING_SENSITIVITY[_aid])
    for _aid, _spec in ATOM_CATALOG.items()
}


def get_atom(atom_id: str) -> AtomSpec:
    if atom_id not in ATOM_CATALOG:
        raise ValueError(f"Unknown atom_id {atom_id!r}; supported={sorted(ATOM_CATALOG)}")
    return ATOM_CATALOG[atom_id]


def get_recipe(recipe_id: str) -> ScenarioRecipe:
    if recipe_id not in SCENARIO_RECIPES:
        raise ValueError(f"Unknown recipe_id {recipe_id!r}; supported={sorted(SCENARIO_RECIPES)}")
    return SCENARIO_RECIPES[recipe_id]


def list_atoms(*, category: str | None = None) -> list[dict[str, Any]]:
    items = list(ATOM_CATALOG.values())
    if category:
        items = [a for a in items if a.category == category]
    return [a.to_dict() for a in items]


def list_recipes() -> list[dict[str, Any]]:
    return [r.to_dict() for r in SCENARIO_RECIPES.values()]


def resolve_atom_engine(
    atom: AtomSpec,
    *,
    requested_engine: str = "auto",
    available_engines: Collection[str] | None = None,
) -> str:
    """Resolve the execution engine for an atom with strict semantic auto-routing."""
    return resolve_atom_engine_decision(
        atom,
        requested_engine=requested_engine,
        available_engines=available_engines,
    ).engine


_INTENSITY_SCALES: dict[str, float] = {
    "quick": 0.5,
    "standard": 1.0,
    "heavy": 2.0,
}


def _normalize_execution_policy(
    raw: dict[str, Any] | None,
    *,
    recipe_id: str | None = None,
) -> dict[str, Any]:
    src = dict(raw or {})
    default_failure = "continue_on_failure" if recipe_id == "soak_24h_unattended" else "fail_fast"
    failure_policy = str(src.get("failure_policy") or default_failure).strip().lower()
    if failure_policy not in ("fail_fast", "continue_on_failure"):
        failure_policy = default_failure
    policy: dict[str, Any] = {"failure_policy": failure_policy}
    int_bounds = (
        ("max_stage_retries", 0, 5),
        ("warmup_requests", 0, 16),
        ("transient_retry_max", 0, 5),
        ("circuit_breaker_threshold", 3, 100),
        ("worker_processes", 1, 8),
        ("soak_duration_sec", 60, 86400),
    )
    for key, lo, hi in int_bounds:
        if src.get(key) is not None and str(src.get(key)).strip() != "":
            policy[key] = max(lo, min(hi, int(src[key])))
    if src.get("hbm_abort_pct") is not None and str(src.get("hbm_abort_pct")).strip() != "":
        policy["hbm_abort_pct"] = max(70.0, min(99.0, float(src["hbm_abort_pct"])))
    if src.get("request_rate") is not None and str(src.get("request_rate")).strip() != "":
        rr = float(src["request_rate"])
        if rr > 0:
            policy["request_rate"] = round(rr, 3)
    if src.get("slo_ttft_ms") is not None and str(src.get("slo_ttft_ms")).strip() != "":
        policy["slo_ttft_ms"] = max(50.0, float(src["slo_ttft_ms"]))
    if src.get("slo_tpot_ms") is not None and str(src.get("slo_tpot_ms")).strip() != "":
        policy["slo_tpot_ms"] = max(5.0, float(src["slo_tpot_ms"]))
    if recipe_id == "soak_24h_unattended":
        policy.setdefault("soak_duration_sec", 86400)
        policy.setdefault("transient_retry_max", 2)
        policy.setdefault("circuit_breaker_threshold", 15)
        policy.setdefault("warmup_requests", 2)
    return policy


def compose_experiment_spec(
    *,
    node_id: str,
    service_id: str = "",
    isolation_policy: str = "",
    atom_ids: Sequence[str] | None = None,
    recipe_id: str | None = None,
    model: str = "DeepSeek-V4-Flash",
    load_mode: str = "remote",
    engine: str = "auto",
    target_port: int = 8000,
    target_urls: Sequence[str] = (),
    name: str | None = None,
    description: str = "",
    available_engines: Collection[str] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
    intensity: str = "standard",
    execution_policy: dict[str, Any] | None = None,
    topology_auto: bool = True,
    routing_overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose a plan_experiment()-compatible spec from atom_ids and/or a scenario recipe."""

    if not str(node_id or "").strip() and not str(service_id or "").strip():
        raise ValueError("compose_experiment_spec requires node_id or service_id")
    LoadMode(load_mode)
    if engine != "auto":
        LoadGenEngine(engine)

    intensity_key = str(intensity or "standard").strip().lower()
    if intensity_key not in _INTENSITY_SCALES:
        raise ValueError(f"Unsupported intensity {intensity!r}; supported={sorted(_INTENSITY_SCALES)}")
    scale = _INTENSITY_SCALES[intensity_key]
    policy = _normalize_execution_policy(execution_policy, recipe_id=recipe_id)
    from inferbench.domain.routing_policy import normalize_legacy_routing_inputs

    routing_input = dict(routing_overrides or {})
    routing_input["topology_auto"] = bool(topology_auto)
    resolved_routing_overrides, routing_warnings = normalize_legacy_routing_inputs(routing_input)

    selected_ids: list[str] = []
    recipe_obj: ScenarioRecipe | None = None
    if recipe_id:
        recipe_obj = get_recipe(recipe_id)
        selected_ids.extend(recipe_obj.atom_ids)
    if atom_ids:
        for aid in atom_ids:
            aid_clean = str(aid).strip()
            if aid_clean and aid_clean not in selected_ids:
                selected_ids.append(aid_clean)

    if not selected_ids:
        raise ValueError("compose_experiment_spec requires non-empty recipe_id or atom_ids")

    atoms = [get_atom(aid) for aid in selected_ids]
    urls = [str(u).strip() for u in target_urls if str(u).strip()]
    ov_map = overrides or {}

    stages: list[dict[str, Any]] = []
    resolved_engines: dict[str, str] = {}
    engine_decisions: dict[str, dict[str, Any]] = {}
    seq = 1
    for atom in atoms:
        decision = resolve_atom_engine_decision(
            atom,
            requested_engine=engine,
            available_engines=available_engines,
        )
        resolved_eng = decision.engine
        resolved_engines[atom.atom_id] = resolved_eng
        engine_decisions[atom.atom_id] = decision.to_dict()
        atom_ov = dict(ov_map.get(atom.atom_id) or {})
        atom_extra_ov = dict(atom_ov.pop("extra_params", {}) or {})

        for tmpl in atom.stage_templates:
            extra = dict(tmpl.extra_params)
            extra.update(atom_extra_ov)
            extra.setdefault("atom_id", atom.atom_id)
            extra.setdefault("atom_category", atom.category)
            extra["semantic_scope"] = "full" if tmpl.profile == "env_probe" else decision.semantic_scope
            extra["engine_selection_reason"] = decision.reason
            extra["telemetry_level"] = "per_request" if tmpl.profile == "env_probe" else decision.telemetry_level
            extra["execution_policy"] = dict(policy)
            for flat_key in (
                "warmup_requests",
                "transient_retry_max",
                "circuit_breaker_threshold",
                "worker_processes",
                "hbm_abort_pct",
            ):
                if flat_key in policy:
                    extra.setdefault(flat_key, policy[flat_key])
            if "request_rate" in policy and "request_rate" not in atom_extra_ov and tmpl.profile != "env_probe":
                extra["request_rate"] = policy["request_rate"]
            if "slo_ttft_ms" in policy:
                extra["slo_ttft_ms"] = policy["slo_ttft_ms"]
            if "slo_tpot_ms" in policy:
                extra["slo_tpot_ms"] = policy["slo_tpot_ms"]
            if tmpl.profile == "soak_endurance":
                if "duration_sec" not in atom_extra_ov and "soak_duration_sec" in policy:
                    extra["duration_sec"] = int(policy["soak_duration_sec"])
                dur = int(extra.get("duration_sec", tmpl.estimated_duration_sec) or 300)
                if "window_sec" not in atom_extra_ov:
                    extra["window_sec"] = 300 if dur >= 7200 else (120 if dur >= 1200 else 60)
            if not urls and target_port:
                extra.setdefault("target_port", int(target_port))
            extra["routing_sensitivity"] = atom.routing_sensitivity
            for _rk, _rv in resolved_routing_overrides.items():
                extra.setdefault(_rk, _rv)

            is_probe = tmpl.profile == "env_probe"
            def_conc = tmpl.concurrency if is_probe else max(1, int(round(tmpl.concurrency * scale)))
            def_reqs = tmpl.num_requests if is_probe else max(1, int(round(tmpl.num_requests * scale)))
            est_dur = int(atom_ov.get("estimated_duration_sec", tmpl.estimated_duration_sec))
            if tmpl.profile == "soak_endurance" and "duration_sec" in extra:
                est_dur = max(est_dur, int(extra["duration_sec"]))

            st: dict[str, Any] = {
                "seq_no": seq,
                "stage_name": f"{seq:02d}_{tmpl.stage_suffix}",
                "node_id": "" if service_id else node_id,
                "profile": tmpl.profile,
                "load_mode": load_mode,
                "engine": LoadGenEngine.HTTPX.value if is_probe else resolved_eng,
                "model": str(atom_ov.get("model", model)),
                "concurrency": max(1, int(atom_ov.get("concurrency", def_conc))),
                "num_requests": max(1, int(atom_ov.get("num_requests", def_reqs))),
                "prompt_tokens": int(atom_ov.get("prompt_tokens", tmpl.prompt_tokens)),
                "max_tokens": int(atom_ov.get("max_tokens", tmpl.max_tokens)),
                "estimated_duration_sec": max(1, est_dur),
                "extra_params": extra,
            }
            if service_id:
                st["service_id"] = service_id
            if isolation_policy:
                st["isolation_policy"] = isolation_policy
            if urls:
                st["target_urls"] = list(urls)
            stages.append(st)
            seq += 1

    target_label = service_id or node_id
    default_name = (
        f"{recipe_obj.recipe_id}-{target_label}"
        if recipe_obj is not None
        else f"composed-{'-'.join(selected_ids[:3])}-{target_label}"
    )
    default_desc = (
        recipe_obj.description
        if recipe_obj is not None
        else f"Composed atomic experiment ({len(selected_ids)} atoms): {', '.join(selected_ids)}"
    )
    routing_payload = {
        "topology_auto": bool(resolved_routing_overrides.get("topology_auto", True)),
        "explicit_overrides": {
            k: v for k, v in resolved_routing_overrides.items() if k != "topology_auto"
        },
    }
    out = {
        "name": name or default_name,
        "description": description or default_desc,
        "notes": (
            f"composed_atoms={','.join(selected_ids)}; "
            f"recipe={recipe_obj.recipe_id if recipe_obj else 'custom'}; "
            f"engine_mode={engine}; intensity={intensity_key}; "
            f"failure_policy={policy['failure_policy']}"
        ),
        "stages": stages,
        "metadata": {
            "recipe_id": recipe_obj.recipe_id if recipe_obj else None,
            "atom_ids": selected_ids,
            "resolved_engines": resolved_engines,
            "engine_decisions": engine_decisions,
            "semantic_scope": (
                "generic"
                if any(d.get("semantic_scope") == "generic" for d in engine_decisions.values())
                else "full"
            ),
            "intensity": intensity_key,
            "execution_policy": policy,
        },
    }
    out["target"] = {"node_id": str(node_id or ""), "service_id": str(service_id or "")}
    out["routing"] = routing_payload
    out["warnings"] = list(routing_warnings)
    return out
