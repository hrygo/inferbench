# Profile、原子实验、场景配方与预设速查

## 1. 25 个内置 Profile（+ 零压测 `env_probe`）

| 分类 | Profile | 典型用途 |
|---|---|---|
| 探活/冒烟 | `env_probe`（非 `BUILTIN_PROFILES`）、`smoke` | 零压测探活 `/v1/models` 与基线遥测；低并发首字与非空正文冒烟 |
| 拓扑/A-B | `ab` | 多 Worker `session-affinity` / `round-robin` 对照，支撑 S1 `2×TP4 vs 1×TP8` 六门禁 |
| KV/前缀 | `prefix_cold_warm`、`prefix_ratio_matrix`、`prefix_cache_zipf`、`kv_cache_eviction_thrash`、`rag_shared_knowledge_qa`、`router_session_affinity` | 冷热对拍、0%/50%/85% 矩阵、Zipf 访问、工作集驱逐抖动、RAG 70% 共享文档问答、sgl-router `session_aware` 自定义 Header 粘性命中 |
| 长程编码 | `coding_long_horizon`、`coding_branching_tree`、`spec_decode_code_edit` | 多轮编码与 `tool_pause_ms`、树形分支复用、投机解码 diff 阶梯 |
| 长上下文/干扰 | `long_context`、`prefill_decode_interference` | 4K→64K 上下文阶梯、背景 decode 与突发 prefill 双流干扰 |
| 流量回放 | `heavy_tail_replay`、`conversation_replay`、`poisson_burst_arrival` | 重尾回放、确定性多轮与 OTel GenAI trace 回放、开环泊松 3× 突发 |
| 深度推理 | `reasoning_cot_asymmetric` | 短输入长 CoT 思考链非对称负载（`reasoning_tokens_ratio` / ITL） |
| 质量/结构化 | `tool_call_gate`、`structured_json_constrained`、`tp_quality_probe`、`parity`、`intel` | 工具调用 Schema、嵌套 JSON 约束、TP 探针、DSpark Parity、统一 500 题智能评测（默认 30 题按 8 维分层抽样，支持全量） |
| 向量/稳定性 | `embedding_rerank`、`soak`、`soak_endurance` | 向量/重排吞吐、长稳压测、5 分钟~24h 滚动窗口漂移与熔断浸泡 |

`intel` 内置统一 500 题智能题库（`builtin_intelligence_500`，版本 `builtin-500-v1`），题目统一编号 `intel_001`–`intel_500`，按 8 个能力维度和 40 个类别归类，不区分来源批次：

- `general_reasoning`（通用推理）6 题、`tool_planning`（工具规划）8 题、`context_retrieval`（上下文检索）8 题、`deterministic_execution`（确定性执行）8 题、`code_generation`（代码生成）170 题、`math_word_problems`（数学应用题）100 题、`chinese_subject_knowledge`（中文学科知识）100 题、`multidisciplinary_subject_knowledge`（多学科知识）100 题。
- 默认按 `num_requests` 从统一题库做确定性、按维度分层的抽样，题目不重复；`num_requests=500` 运行全量题库。较小规模会覆盖全部 8 个维度，并兼顾难度层次。

`extra_params.dimensions` 按规范维度或兼容别名过滤（如 `general` / `agentic` / `multineedle` / `parity` / `coding` / `math`）；未知维度、空交集或 `num_requests > 500` 均直接报错，不会静默回退。外部 JSONL 仍可通过 `extra_params.dataset_path` 覆盖，但不能与 `question_set` 组合。`intel_5d_eval` 与 `init-spec --preset intel` 默认运行 30 题分层抽样。归档保留 `difficulty` / `suite_version` / `source_suite` / `source_version` / `grader_type` / `lang`；评分器 v2.4 输出 `dimension_labels`、`difficulty_breakdown`、`suite_breakdown` 与 `suite_labels`。完整 500 题表见 [intel-question-bank-500.md](../../../../docs/architecture/inference-optimization/intel-question-bank-500.md)。

## 2. 10 大类与 20 个原子实验

- `preflight_health`：`env_probe_and_liveness`、`baseline_smoke`
- `kv_cache`：`prefix_cold_warm_pair`、`prefix_ratio_matrix`、`kv_cache_eviction_thrash`、`rag_shared_knowledge_qa`、`router_session_affinity_kv`
- `long_horizon_coding`：`coding_multiturn_session`、`coding_branching_tree`
- `decode_accel`：`spec_decode_code_edit`
- `long_context`：`prefill_decode_interference`、`context_length_ladder`
- `slo_capacity`：`goodput_concurrency_sweep`
- `quality_gate`：`tool_call_structured_gate`、`intel_5d_eval`、`structured_json_constrained`
- `trace_replay`：`heavy_tail_trace_replay`、`poisson_burst_arrival`
- `reasoning_agent`：`reasoning_cot_asymmetric`
- `stability_soak`：`soak_endurance_stability`

## 3. 8 套场景配方（`--recipe`）

| `recipe_id` | 适用场景 |
|---|---|
| `quick_onboarding_check` | 新节点快速接入验收 |
| `coding_agent_full_suite` | 长程编码 Agent 全套基准 |
| `speculative_rollout_gate` | 投机解码上线前加速与拐点门禁 |
| `long_ctx_chunked_tuning` | 长上下文与 chunked prefill 调优 |
| `production_goodput_sizing` | 生产 SLO Goodput 容量摸高 |
| `reasoning_model_eval` | 深度推理长 CoT 模型专项评测 |
| `soak_24h_unattended` | 24h 无人值守稳态与漂移验收 |
| `router_session_kv_ablation` | sgl-router `session_aware` 多 Worker 网关粘性 Sticky vs `omit_header` 消融验证 |

## 4. 5 个 `init-spec` 预设（`--preset`）

`ab`、`s1_acceptance`、`intel`、`tp_quality_probe`、`long_context`。

## 5. `conversation_replay` 关键 `extra_params`

- 默认合成：`sessions`（8）、`turns_per_session`（4）、`seed`（42）、`system_prompt`。
- trace 回放：`trace_path`（本地 JSONL / OTel GenAI trace）或 `trace_records`，以及 `repeat`（是否循环）。

## 6. SSE 计量、思考控制与预热 `extra_params`

- `include_usage`：流式 OpenAI-compatible 请求默认注入 `stream_options.include_usage=true`，优先用服务端 `usage.completion_tokens`、`usage.completion_tokens_details.reasoning_tokens`、`usage.generation_duration` 计算 TPOT、TPS 与思考占比；设为 `false` 可关闭注入以兼容特殊网关。
- `chat_template_kwargs`：按阶段透传并合并到请求体，例如 `{"enable_thinking": false}` 可关闭思考模型的长 CoT；`tool_call_gate` 与 `structured_json_constrained` 默认关闭思考，可用 `disable_thinking: false` 恢复。
- `warmup_requests`：先发送不计入指标的预热请求；`prefix_cold_warm_pair` 的 warm 阶段默认预热 2 次，确保共享前缀在换后缀请求上命中。
- 正文与 `reasoning_content` 分开计量：`content_empty`、tag leak、工具调用与 JSON Schema 校验只看最终正文，`reasoning_tokens_ratio` 单独统计思考 token。

## 7. `router_session_affinity`（`sgl-router --policy session_aware`）关键参数

- 典型自定义 Header：通过 `routing_overrides.session_id_header` 或 CLI `--session-id-header` 指定（如 `x-deepseek-harness-session-id`）。
- 默认单阶段 Sticky：`sessions=16`、`concurrency=16`、`turns_per_session=4`（适配 4~8 Worker 负载均衡）、`prompt_tokens=12288`、`shared_prefix_ratio=0.85`、`turn_growth_tokens=256`、`ordered_by_session=true`。
- 两阶段消融对拍：通过配方 `router_session_kv_ablation` 默认启用 Sticky + Unpinned（`omit_header`），或在 `overrides.router_session_affinity_kv` 中设置 `include_unpinned_control: true|false` 自由切换单/双阶段；`unpinned_mode` 支持 `omit_header`（默认）或 `random_session`。
- 关键输出：`ttft_cold_p95_ms`、`ttft_warm_p95_ms`、`cold_vs_warm_speedup`、`warm_cache_hit_rate`、`warm_hit_consistency`（检测 `balanced` 策略 spillover），两阶段自动汇总 `router_affinity_ttft_speedup` 与 `router_affinity_cache_hit_gain`。
