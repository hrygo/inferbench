"""Extended MECE & best-practice Atomic Experiments & Scenario Recipes (Design v1.3/v1.4).

Adds 3 categories (`reasoning_agent`, `stability_soak`, `pd_disaggregation`),
12 industry-standard atomic experiments (reasoning, KV eviction, RAG, Poisson burst,
JSON Schema, 24h soak, conversation trace replay, numeric logprob parity,
real embedding/rerank HTTP throughput, disaggregated PD KV transfer, adaptive SLO
knee-point finder, multi-LoRA adapter switching), and 3 scenario recipes
(`reasoning_model_eval`, `soak_24h_unattended`, `pd_disaggregated_tuning`).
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
    "pd_disaggregation": "分离式 Prefill/Decode 与跨节点 KV 传输",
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
        primary_metrics=("reasoning_tokens_ratio", "single_stream_tps", "itl_p95_ms", "tpot_p95_ms", "hbm_peak_pct"),
        tuning_knobs=("concurrency_steps", "max_tokens", "--reasoning-parser", "--mem-fraction-static", "--kv-cache-dtype"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="reasoning_cot",
                profile="reasoning_cot_asymmetric",
                concurrency=4,
                num_requests=8,
                prompt_tokens=1024,
                max_tokens=4096,
                estimated_duration_sec=240,
                extra_params={"expect_reasoning": True},
                min_requests=4,
            ),
        ),
    ),
    "kv_cache_eviction_thrash": AtomSpec(
        atom_id="kv_cache_eviction_thrash",
        category="kv_cache",
        title="KV 缓存驱逐与抖动压测 (KV Eviction Thrash)",
        purpose="在高并发下轮换 K 组独立共享前缀工作集（默认 3 组，支持 2–64 组与最高 95% 前缀复用），验证多 Rank 缓存分布、Radix/APC 驱逐与 TTFT P99 尖峰。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("KvCacheEvictionThrashProfile", "HttpxAsyncLoadGen"),
        primary_metrics=("ttft_p95_ms", "ttft_p99_ms", "retracted_delta", "cache_hit_rate"),
        tuning_knobs=("pool_count", "shared_prefix_ratio", "--mem-fraction-static", "--schedule-policy", "--enable-prefix-caching"),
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
                min_requests=8,
            ),
        ),
    ),
    "rag_shared_knowledge_qa": AtomSpec(
        atom_id="rag_shared_knowledge_qa",
        category="kv_cache",
        title="RAG 共享知识库问答 (RAG Shared-Block QA)",
        purpose="模拟 70% 共享知识文档块 + 30% 独立用户提问的真实 RAG 流量分布，分离冷/热 TTFT 与缓存加速收益。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("RagSharedKnowledgeProfile", "HttpxAsyncLoadGen"),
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
                min_requests=8,
            ),
        ),
    ),
    "poisson_burst_arrival": AtomSpec(
        atom_id="poisson_burst_arrival",
        category="trace_replay",
        title="Poisson 突发到达流控 (Poisson Burst Arrival)",
        purpose="以开环泊松过程到达率叠加周期性突发流量（3× 倍率），避免闭环压测掩盖排队延迟与队头阻塞效应。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("PoissonBurstProfile", "HttpxAsyncLoadGen"),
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
                min_requests=8,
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
                min_requests=4,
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
    "conversation_trace_replay": AtomSpec(
        atom_id="conversation_trace_replay",
        category="trace_replay",
        title="多轮对话 Trace 回放 (Conversation Trace Replay)",
        purpose="支持 OTel GenAI / ShareGPT JSONL 真实多轮对话回放与确定性多轮合成，默认启用 per-session 因果调度与会话亲和路由。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("ConversationReplayProfile", "HttpxAsyncLoadGen"),
        primary_metrics=("ttft_p95_ms", "tpot_p95_ms", "agg_output_tps", "cache_hit_rate"),
        tuning_knobs=("trace_path", "repeat", "sessions", "turns", "--enable-prefix-caching"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="conversation_replay",
                profile="conversation_replay",
                concurrency=8,
                num_requests=24,
                prompt_tokens=4096,
                max_tokens=256,
                estimated_duration_sec=150,
                extra_params={"sessions": 4, "turns": 6},
                min_requests=6,
                allow_concurrency_scaling=True,
            ),
        ),
    ),
    "numeric_logprob_parity": AtomSpec(
        atom_id="numeric_logprob_parity",
        category="quality_gate",
        title="数值 Logprob 一致性与防挂起门禁 (Numeric Logprob Parity)",
        purpose="通过 temp=0 成对请求采集 top-5 logprobs 计算确定性一致率与 KL 漂移 P95，并叠加 temp=1 突发探针检查挂起故障。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("ParityProfile", "ParityMetrics", "HttpxAsyncLoadGen"),
        primary_metrics=("deterministic_match_rate", "top5_logprob_kl_p95", "burst_hang_count"),
        tuning_knobs=("deterministic_samples", "burst_samples", "--quantization", "--tp-size"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="numeric_parity",
                profile="parity",
                concurrency=8,
                num_requests=16,
                prompt_tokens=64,
                max_tokens=64,
                estimated_duration_sec=120,
                extra_params={"deterministic_samples": 8, "burst_samples": 8},
                min_requests=4,
                allow_concurrency_scaling=False,
            ),
        ),
    ),
    "embedding_rerank_throughput": AtomSpec(
        atom_id="embedding_rerank_throughput",
        category="slo_capacity",
        title="Embedding 与 Rerank 协议吞吐 (Embedding/Rerank Throughput)",
        purpose="真实调用非流式 /v1/embeddings 与 /v1/rerank HTTP 协议端点，输出分端点延迟 P95 与吞吐 RPS。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("EmbeddingRerankProfile", "HttpxAsyncLoadGen"),
        primary_metrics=("e2e_p95_ms", "embedding_rerank_summary", "ok_count"),
        tuning_knobs=("mode", "batch_size", "rerank_docs"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="embedding_rerank",
                profile="embedding_rerank",
                concurrency=8,
                num_requests=24,
                prompt_tokens=512,
                max_tokens=1,
                estimated_duration_sec=90,
                extra_params={"mode": "mixed", "batch_size": 4, "rerank_docs": 8},
                min_requests=4,
                allow_concurrency_scaling=True,
            ),
        ),
    ),
    "disaggregated_pd_transfer": AtomSpec(
        atom_id="disaggregated_pd_transfer",
        category="pd_disaggregation",
        title="分离式 P/D KV 传输压测 (Disaggregated PD Transfer)",
        purpose="面向 P/D 分离拓扑，拆分为高输入短输出（测 KV Transfer 延迟）与中输入长输出（测 Decode 池带宽与排队）双子阶段，联动引擎 kv_transfer_time_avg_ms。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("DisaggregatedPdTransferProfile", "EnginePromCollector"),
        primary_metrics=("ttft_p95_ms", "tpot_p95_ms", "engine_kv_transfer_time_avg_ms", "queue_depth"),
        tuning_knobs=("pd_phase", "kv_transfer_max_tokens", "decode_pool_max_tokens", "--disaggregation-transfer-backend"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="pd_kv_transfer",
                stage_label="KV 传输短输出 (16K→16)",
                profile="disaggregated_pd_transfer",
                concurrency=4,
                num_requests=12,
                prompt_tokens=16384,
                max_tokens=16,
                estimated_duration_sec=120,
                extra_params={"pd_phase": "kv_transfer_short_out"},
                min_requests=4,
                allow_concurrency_scaling=True,
            ),
            AtomStageTemplate(
                stage_suffix="pd_decode_pool",
                stage_label="Decode 池长输出 (4K→512)",
                profile="disaggregated_pd_transfer",
                concurrency=8,
                num_requests=16,
                prompt_tokens=4096,
                max_tokens=512,
                estimated_duration_sec=180,
                extra_params={"pd_phase": "decode_pool_bandwidth"},
                min_requests=4,
                allow_concurrency_scaling=True,
            ),
        ),
    ),
    "slo_knee_point_finder": AtomSpec(
        atom_id="slo_knee_point_finder",
        category="slo_capacity",
        title="SLO 饱和拐点自动探测 (SLO Knee-Point Finder)",
        purpose="基于开环泊松到达率执行自适应步进与二分搜索，自动定位满足 TTFT/TPOT SLO 达成率的最大稳定 Goodput QPS 并输出完整扫描轨迹。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("SloKneeController", "OpenLoopSchedule"),
        primary_metrics=("slo_knee_max_goodput_rps", "slo_knee_request_rate_rps", "ttft_p95_ms", "tpot_p95_ms"),
        tuning_knobs=("rate_bounds", "slo_ttft_ms", "slo_tpot_ms", "slo_attainment_min", "max_iterations", "probe_requests_per_step"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="slo_knee_finder",
                profile="slo_knee_point_finder",
                concurrency=16,
                num_requests=20,
                prompt_tokens=4096,
                max_tokens=256,
                estimated_duration_sec=240,
                extra_params={
                    "slo_ttft_ms": 2000.0,
                    "slo_tpot_ms": 50.0,
                    "slo_attainment_min": 0.95,
                    "rate_bounds": [1.0, 16.0],
                    "max_iterations": 5,
                    "probe_requests_per_step": 20,
                },
                min_requests=4,
                allow_concurrency_scaling=True,
            ),
        ),
    ),
    "multi_lora_adapter_switch": AtomSpec(
        atom_id="multi_lora_adapter_switch",
        category="decode_accel",
        title="多 LoRA 适配器动态切换 (Multi-LoRA Adapter Switch)",
        purpose="按 uniform 或 Zipf 分布动态切换请求 model（LoRA 适配器），量化多适配器切换 TTFT 抖动与分适配器吞吐损耗。",
        preferred_engines=("httpx",),
        fallback_engine="httpx",
        reuse_components=("MultiLoRaAdapterSwitchProfile", "ParityMetrics"),
        primary_metrics=("lora_switch_jitter_ms", "ttft_p95_ms", "tpot_p95_ms", "lora_adapter_breakdown"),
        tuning_knobs=("lora_models", "selection_strategy", "zipf_alpha", "--max-loras", "--max-cpu-loras"),
        stage_templates=(
            AtomStageTemplate(
                stage_suffix="multi_lora_switch",
                profile="multi_lora_adapter_switch",
                concurrency=8,
                num_requests=24,
                prompt_tokens=2048,
                max_tokens=128,
                estimated_duration_sec=120,
                extra_params={"selection_strategy": "zipf", "zipf_alpha": 1.2},
                min_requests=8,
                allow_concurrency_scaling=True,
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
                min_requests=4,
                allow_concurrency_scaling=True,
            ),
        ),
    ),
}

EXTENDED_SCENARIO_RECIPES: dict[str, ScenarioRecipe] = {
    "reasoning_model_eval": ScenarioRecipe(
        recipe_id="reasoning_model_eval",
        title="推理思考模型专项评测 (Reasoning Model Eval)",
        description="面向 DeepSeek-R1/长思考链模型：覆盖探活、冒烟、非对称 CoT 推理、KV 缓存驱逐抖动、嵌套 JSON Schema 约束与 8 维统一 500 题智能门禁。",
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
    "pd_disaggregated_tuning": ScenarioRecipe(
        recipe_id="pd_disaggregated_tuning",
        title="分离式 P/D 调优验收 (PD Disaggregated Tuning)",
        description="面向分离式 Prefill/Decode 集群：探活与冒烟后串联跨节点 KV 传输双子阶段、P/D 混合干扰与 SLO 饱和拐点自动探测，定位最优 xPyD 配比。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "disaggregated_pd_transfer",
            "prefill_decode_interference",
            "slo_knee_point_finder",
        ),
        target_use_case="分离式 PD 架构 KV 传输开销评估与 xPyD 配比调优",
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


def expand_router_session_templates(
    atom: AtomSpec,
    templates: list[AtomStageTemplate],
    *,
    recipe_id: str | None,
    atom_ov: dict[str, object],
    atom_extra_ov: dict[str, object],
) -> list[AtomStageTemplate]:
    """Optionally append the unpinned control stage for ``router_session_affinity_kv``."""
    if atom.atom_id != "router_session_affinity_kv" or not templates:
        return templates
    raw_flag = atom_ov.pop("include_unpinned_control", None)
    if raw_flag is None:
        raw_flag = atom_extra_ov.pop("include_unpinned_control", None)
    if raw_flag is None:
        include_control = recipe_id == "router_session_kv_ablation"
    elif isinstance(raw_flag, bool):
        include_control = raw_flag
    else:
        include_control = str(raw_flag).strip().lower() in ("1", "true", "yes", "on")
    if not include_control:
        return templates
    base = templates[0]
    unpinned_mode = str(atom_extra_ov.get("unpinned_mode") or "omit_header").strip().lower()
    if unpinned_mode not in ("omit_header", "random_session"):
        raise ValueError(
            f"Unsupported unpinned_mode {unpinned_mode!r}; supported=['omit_header', 'random_session']"
        )
    ctrl_extra = dict(base.extra_params)
    ctrl_extra.update(
        {
            "affinity_mode": "unpinned",
            "unpinned_mode": unpinned_mode,
            "routing_sensitivity": "stateless_load",
            "seed": 271,
        }
    )
    if unpinned_mode == "omit_header":
        ctrl_extra.update(
            {
                "dp_routing_owner": "external_router",
                "routing_mode": "disabled",
                "wire_mode": "none",
                "session_id_header": "",
            }
        )
    else:
        ctrl_extra.update(
            {
                "dp_routing_owner": "external_router",
                "routing_mode": "session_header_only",
                "wire_mode": "session_header",
            }
        )
    return [
        *templates,
        AtomStageTemplate(
            stage_suffix="router_session_unpinned",
            profile=base.profile,
            concurrency=base.concurrency,
            num_requests=base.num_requests,
            prompt_tokens=base.prompt_tokens,
            max_tokens=base.max_tokens,
            estimated_duration_sec=base.estimated_duration_sec,
            extra_params=ctrl_extra,
            min_requests=base.min_requests,
            allow_concurrency_scaling=base.allow_concurrency_scaling,
        ),
    ]
