"""Extended best-practice Atomic Experiments & Scenario Recipes (Design v1.3).

Adds 2 categories (`reasoning_agent`, `stability_soak`), 6 industry-standard atomic
experiments (MLPerf / vLLM / SGLang / DeepSeek-R1 / Agentic / 24h Soak), and 2
scenario recipes (`reasoning_model_eval`, `soak_24h_unattended`).
"""

from __future__ import annotations

from inferbench.domain.models import (
    AtomSpec,
    AtomStageTemplate,
    ScenarioRecipe,
)

EXTENDED_ATOM_CATEGORIES: dict[str, str] = {
    "reasoning_agent": "深度推理与长 CoT 思考",
    "stability_soak": "长时稳态与 24h 无人值守",
}

EXTENDED_ATOM_CATALOG: dict[str, AtomSpec] = {
    "reasoning_cot_asymmetric": AtomSpec(
        atom_id="reasoning_cot_asymmetric",
        category="reasoning_agent",
        title="深度推理长 CoT 非对称负载 (Reasoning CoT Asymmetric)",
        purpose="模拟短输入、超长思考链输出（DeepSeek-R1/o3 类）非对称负载，观测思考 Token 占比、长尾 ITL 与 KV 内存驻留压力。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("ReasoningCotProfile", "HttpxAsyncLoadGen"),
        primary_metrics=("reasoning_tokens_ratio", "itl_p95_ms", "tpot_p95_ms", "hbm_peak_pct"),
        tuning_knobs=("max_tokens", "--reasoning-parser", "--mem-fraction-static", "--kv-cache-dtype"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="reasoning_cot",
                profile="reasoning_cot_asymmetric",
                concurrency=4,
                num_requests=8,
                prompt_tokens=1024,
                max_tokens=2048,
                estimated_duration_sec=240,
                extra_params={"expect_reasoning": True},
            ),
        ),
    ),
    "kv_cache_eviction_thrash": AtomSpec(
        atom_id="kv_cache_eviction_thrash",
        category="kv_cache",
        title="KV 缓存驱逐与抖动压测 (KV Eviction Thrash)",
        purpose="在高并发下轮换 3 组独立 16K 共享前缀工作集，触发 Radix/APC 驱逐与重算，检测 retracted 抖动及 TTFT P99 尖峰。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("KvCacheEvictionThrashProfile", "HttpxAsyncLoadGen"),
        primary_metrics=("ttft_p95_ms", "ttft_p99_ms", "retracted_delta", "cache_hit_rate"),
        tuning_knobs=("pool_count", "--mem-fraction-static", "--schedule-policy", "--enable-prefix-caching"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="kv_eviction",
                profile="kv_cache_eviction_thrash",
                concurrency=12,
                num_requests=24,
                prompt_tokens=16384,
                max_tokens=128,
                estimated_duration_sec=180,
                extra_params={"pool_count": 3, "shared_prefix_ratio": 0.80, "seed": 53},
            ),
        ),
    ),
    "rag_shared_knowledge_qa": AtomSpec(
        atom_id="rag_shared_knowledge_qa",
        category="kv_cache",
        title="RAG 共享知识库问答 (RAG Shared-Block QA)",
        purpose="模拟 70% 共享知识文档块 + 30% 独立用户提问的真实 RAG 流量分布，分离冷/热 TTFT 与缓存加速收益。",
        preferred_engines=("sglang_bench", "vllm_bench", "evalscope", "httpx"),
        fallback_engine="httpx",
        reuse_components=("SGLangBenchAdapter", "VLLMBenchAdapter", "RagSharedKnowledgeProfile"),
        primary_metrics=("ttft_cold_p95_ms", "ttft_warm_p95_ms", "cold_vs_warm_speedup", "agg_output_tps"),
        tuning_knobs=("shared_prefix_ratio", "doc_blocks", "--enable-prefix-caching", "--radix-attention"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="rag_shared_qa",
                profile="rag_shared_knowledge_qa",
                concurrency=8,
                num_requests=16,
                prompt_tokens=10240,
                max_tokens=256,
                estimated_duration_sec=120,
                extra_params={"shared_prefix_ratio": 0.70, "doc_blocks": 2, "seed": 89},
            ),
        ),
    ),
    "poisson_burst_arrival": AtomSpec(
        atom_id="poisson_burst_arrival",
        category="trace_replay",
        title="Poisson 突发到达流控 (Poisson Burst Arrival)",
        purpose="以开环泊松过程到达率叠加周期性突发流量（3× 倍率），避免闭环压测掩盖排队延迟与队头阻塞效应。",
        preferred_engines=("evalscope", "vllm_bench", "sglang_bench", "httpx"),
        fallback_engine="httpx",
        reuse_components=("EvalScopeAdapter", "VLLMBenchAdapter", "PoissonBurstProfile"),
        primary_metrics=("ttft_p95_ms", "ttft_p99_ms", "itl_p95_ms", "agg_output_tps"),
        tuning_knobs=("request_rate", "burst_multiplier", "burst_every", "--max-running-requests"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="poisson_burst",
                profile="poisson_burst_arrival",
                concurrency=16,
                num_requests=32,
                prompt_tokens=4096,
                max_tokens=256,
                estimated_duration_sec=150,
                extra_params={"request_rate": 2.5, "burst_multiplier": 3.0, "burst_every": 10, "seed": 42},
            ),
        ),
    ),
    "structured_json_constrained": AtomSpec(
        atom_id="structured_json_constrained",
        category="quality_gate",
        title="嵌套 JSON Schema 约束解码 (Structured JSON Schema)",
        purpose="校验受控 JSON 对象/嵌套 Schema 解码在量化与投机切换后的合法率、空正文率与 TPOT 开销。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("StructuredJsonConstrainedProfile", "HttpxAsyncLoadGen"),
        primary_metrics=("schema_valid_rate", "tpot_p95_ms", "empty_content_count", "tag_leak_count"),
        tuning_knobs=("use_response_format", "--guided-decoding-backend", "--quantization", "--speculative-algorithm"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="json_schema_gate",
                profile="structured_json_constrained",
                concurrency=6,
                num_requests=12,
                prompt_tokens=2048,
                max_tokens=768,
                estimated_duration_sec=120,
                extra_params={"expect_json_schema": True, "use_response_format": True},
            ),
        ),
    ),
    "soak_endurance_stability": AtomSpec(
        atom_id="soak_endurance_stability",
        category="stability_soak",
        title="长时稳态与漂移浸泡压测 (Endurance Soak Stability)",
        purpose="按时长持续发压（支持 5 分钟至 24 小时），以滚动时间窗口监测 TTFT/TPOT 漂移、错误率与 HBM 显存泄漏，内置重试与熔断。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("SoakEnduranceProfile", "RollingSoakTracker", "BoundedReservoir"),
        primary_metrics=("soak_drift_pct", "error_count", "hbm_peak_pct", "ttft_p99_ms"),
        tuning_knobs=("duration_sec", "window_sec", "request_rate", "transient_retry_max", "circuit_breaker_threshold"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="soak_endurance",
                profile="soak_endurance",
                concurrency=8,
                num_requests=120,
                prompt_tokens=4096,
                max_tokens=256,
                estimated_duration_sec=300,
                extra_params={
                    "duration_sec": 300,
                    "window_sec": 60,
                    "request_rate": 1.5,
                    "warmup_requests": 2,
                    "transient_retry_max": 2,
                    "circuit_breaker_threshold": 15,
                },
            ),
        ),
    ),
    "router_session_affinity_kv": AtomSpec(
        atom_id="router_session_affinity_kv",
        category="kv_cache",
        title="网关 Session 粘性 KV 缓存命中 (Router Session-Aware KV)",
        purpose=(
            "面向 sgl-router --policy session_aware 与自定义 --session-id-header（如 x-deepseek-harness-session-id）"
            "多 Worker 网关负载，采用多并发 Session 专属唯一前缀（跨会话零共享）与同会话严格串行多轮，"
            "无混淆量化路由粘性、Warm KV 命中率与过载漂移；默认运行 Sticky 单阶段，"
            "可通过 overrides(include_unpinned_control=true) 或配方 router_session_kv_ablation 追加 omit_header 对照阶段。"
        ),
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("RouterSessionAffinityProfile", "HttpxAsyncLoadGen", "RoutingExecutor"),
        primary_metrics=(
            "ttft_cold_p95_ms",
            "ttft_warm_p95_ms",
            "cold_vs_warm_speedup",
            "warm_cache_hit_rate",
            "warm_hit_consistency",
            "cache_hit_rate",
        ),
        tuning_knobs=(
            "session_id_header",
            "sessions",
            "turns_per_session",
            "shared_prefix_ratio",
            "turn_growth_tokens",
            "turn_pause_ms",
            "include_unpinned_control",
            "unpinned_mode",
            "--policy session_aware",
            "--affinity-mode",
        ),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="router_session_sticky",
                profile="router_session_affinity",
                concurrency=16,
                num_requests=64,
                prompt_tokens=12288,
                max_tokens=128,
                estimated_duration_sec=180,
                extra_params={
                    "affinity_mode": "sticky",
                    "turns_per_session": 4,
                    "shared_prefix_ratio": 0.85,
                    "turn_growth_tokens": 256,
                    "ordered_by_session": True,
                    "dp_routing_owner": "external_router",
                    "routing_mode": "session_header_only",
                    "wire_mode": "session_header",
                    "seed": 131,
                },
            ),
        ),
    ),
}

EXTENDED_SCENARIO_RECIPES: dict[str, ScenarioRecipe] = {
    "reasoning_model_eval": ScenarioRecipe(
        recipe_id="reasoning_model_eval",
        title="推理思考模型专项评测 (Reasoning Model Eval)",
        description="面向 DeepSeek-R1/长思考链模型：覆盖探活、冒烟、非对称 CoT 推理、KV 缓存驱逐抖动、嵌套 JSON Schema 约束与 5 维智能门禁。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "reasoning_cot_asymmetric",
            "kv_cache_eviction_thrash",
            "structured_json_constrained",
            "intel_5d_eval",
        ),
        target_use_case="深度推理模型验收、长 CoT 显存与 ITL 调优",
    ),
    "soak_24h_unattended": ScenarioRecipe(
        recipe_id="soak_24h_unattended",
        title="24 小时无人值守稳态压测 (24h Unattended Soak)",
        description="默认启用 24 小时持续浸泡、滚动窗口漂移检测、瞬态重试、熔断器与跳过失败继续策略，自动产出长稳运行报告。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "soak_endurance_stability",
            "tool_call_structured_gate",
        ),
        target_use_case="上线前 24h 无人值守稳定性、泄漏与漂移验收",
    ),
    "router_session_kv_ablation": ScenarioRecipe(
        recipe_id="router_session_kv_ablation",
        title="网关 Session-Aware KV 粘性消融验证 (Router Session-Aware KV Ablation)",
        description=(
            "面向 sgl-router --policy session_aware 多 Worker 网关（4~8 Worker）：探活与冒烟后默认执行 "
            "Sticky（自定义 Session Header，如 x-deepseek-harness-session-id）与 Unpinned（omit_header 对照）"
            "两阶段消融对拍，量化路由粘性带来的 KV 命中增益与 Warm TTFT 加速；"
            "可通过 overrides 设置 include_unpinned_control=false 仅运行 Sticky 单阶段。"
        ),
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "router_session_affinity_kv",
        ),
        target_use_case="sgl-router session_aware 多 Worker 网关粘性验证、自定义 Header 核验与 spillover 诊断",
    ),
}
