# Profile、原子实验、场景配方与预设速查

## 1. 25 个内置 Profile（+ 零压测 `env_probe` 与 `cache_cleanup`，100% MECE）

> 历史别名（仅受控兼容并输出弃用告警，不计入 `BUILTIN_PROFILES`）：`soak` → `soak_endurance`、`tp_quality_probe` → `tool_call_gate`、`prefix_cache_zipf` → `kv_cache_eviction_thrash`。

| 分类 | Profile | 典型用途 |
|---|---|---|
| 探活/清理/冒烟 | `env_probe`、`cache_cleanup`（均非 `BUILTIN_PROFILES`）、`smoke` | 零压测探活 `/v1/models` 与基线遥测；臂间/阶段间推理缓存清理与冷却隔离；低并发首字与非空正文冒烟 |
| 拓扑/A-B/拐点 | `ab`、`slo_knee_point_finder` | 多 Worker `session-affinity` / `round-robin` 对照；自适应二分搜索最大 SLO Goodput 拐点 |
| KV/前缀 | `prefix_cold_warm`、`prefix_ratio_matrix`、`kv_cache_eviction_thrash`、`rag_shared_knowledge_qa`、`router_session_affinity` | 冷热对拍、0%/50%/85% 矩阵、工作集驱逐抖动（含 Zipf）、RAG 70% 共享文档问答、sgl-router `session_aware` 自定义 Header 粘性命中 |
| 长程编码/加速 | `coding_long_horizon`、`coding_branching_tree`、`spec_decode_code_edit`、`multi_lora_adapter_switch` | 多轮编码与 `tool_pause_ms`、树形分支复用、投机解码 diff 阶梯、多 LoRA 适配器动态切换 |
| 长上下文/PD | `long_context`、`prefill_decode_interference`、`disaggregated_pd_transfer` | 4K→64K 上下文阶梯、背景 decode 与突发 prefill 双流干扰、分离式 P/D KV 传输双子阶段 |
| 流量回放 | `heavy_tail_replay`、`conversation_replay`、`poisson_burst_arrival` | 重尾回放、确定性多轮与 OTel GenAI trace 回放、开环泊松 3× 突发 |
| 深度推理 | `reasoning_cot_asymmetric` | 短输入长 CoT 思考链非对称负载（`reasoning_tokens_ratio` / ITL） |
| 质量/结构化 | `tool_call_gate`、`structured_json_constrained`、`parity`、`intel` | 原生工具调用 Schema、嵌套 JSON 约束、成对 `top-5 logprobs` Parity、统一 500 题智能评测（默认 30 题按 8 维分层抽样，支持全量） |
| 向量/稳定性 | `embedding_rerank`、`soak_endurance` | 真实 `/v1/embeddings` 与 `/v1/rerank` 协议吞吐、5 分钟~24h 滚动窗口漂移与熔断浸泡 |

`intel` 内置统一 500 题智能题库（`builtin_intelligence_500`，版本 `builtin-500-v1`），题目统一编号 `intel_001`–`intel_500`，按 8 个能力维度和 40 个类别归类，不区分来源批次：

- `general_reasoning`（通用推理）6 题、`tool_planning`（工具规划）8 题、`context_retrieval`（上下文检索）8 题、`deterministic_execution`（确定性执行）8 题、`code_generation`（代码生成）170 题、`math_word_problems`（数学应用题）100 题、`chinese_subject_knowledge`（中文学科知识）100 题、`multidisciplinary_subject_knowledge`（多学科知识）100 题。
- 默认按 `num_requests` 从统一题库做确定性、按维度分层的抽样，题目不重复；`num_requests=500` 运行全量题库。较小规模会覆盖全部 8 个维度，并兼顾难度层次。

`extra_params.dimensions` 按规范维度或兼容别名过滤（如 `general` / `agentic` / `multineedle` / `parity` / `coding` / `math`）；未知维度、空交集或 `num_requests > 500` 均直接报错，不会静默回退。外部 JSONL 仍可通过 `extra_params.dataset_path` 覆盖，但不能与 `question_set` 组合。`intel_5d_eval` 与 `init-spec --preset intel` 默认运行 30 题分层抽样。归档保留 `difficulty` / `suite_version` / `source_suite` / `source_version` / `grader_type` / `lang`；评分器 v2.4 输出 `intel_score`（`round(pass_rate × 100, 2)` 百分制）、`pass_rate`、`passed_count`/`http_ok_count`、`coded_pass_rate`、`truncated_count`、`empty_content_count`、`think_tag_leak_count`，以及分维度 `dimensions`（`total`/`passed`/`pass_rate`）、`dimension_labels`、`difficulty_breakdown`、`suite_breakdown` 与 `suite_labels`；`intel_5d_eval` 的 `primary_metrics` 与上述字段名保持一致。完整 500 题表见仓库文档 `docs/architecture/inference-optimization/intel-question-bank-500.md`。

## 2. 11 大类与 27 个原子实验

- `preflight_health`：`env_probe_and_liveness`、`baseline_smoke`
- `kv_cache`：`cache_cleanup`、`prefix_cold_warm_pair`、`prefix_ratio_matrix`、`kv_cache_eviction_thrash`、`rag_shared_knowledge_qa`、`router_session_affinity_kv`
- `long_horizon_coding`：`coding_multiturn_session`、`coding_branching_tree`
- `decode_accel`：`spec_decode_code_edit`、`multi_lora_adapter_switch`
- `long_context`：`prefill_decode_interference`、`context_length_ladder`
- `pd_disaggregation`：`disaggregated_pd_transfer`
- `slo_capacity`：`goodput_concurrency_sweep`、`embedding_rerank_throughput`、`slo_knee_point_finder`
- `quality_gate`：`tool_call_structured_gate`、`intel_5d_eval`、`structured_json_constrained`、`numeric_logprob_parity`
- `trace_replay`：`heavy_tail_trace_replay`、`poisson_burst_arrival`、`conversation_trace_replay`
- `reasoning_agent`：`reasoning_cot_asymmetric`
- `stability_soak`：`soak_endurance_stability`

## 3. 9 套场景配方（`--recipe`）

| `recipe_id` | 适用场景 |
|---|---|
| `quick_onboarding_check` | 新节点快速接入验收 |
| `coding_agent_full_suite` | 长程编码 Agent 全套基准 |
| `speculative_rollout_gate` | 投机解码上线前加速与拐点门禁 |
| `long_ctx_chunked_tuning` | 长上下文与 chunked prefill 调优 |
| `production_goodput_sizing` | 生产 SLO Goodput 容量摸高 |
| `reasoning_model_eval` | 深度推理长 CoT 模型专项评测 |
| `soak_24h_unattended` | 24h 无人值守稳态与漂移验收 |
| `pd_disaggregated_tuning` | 分离式 P/D 传输与 xPyD 配比调优验收 |
| `router_session_kv_ablation` | sgl-router `session_aware` 多 Worker 网关粘性 Sticky vs `omit_header` 消融验证 |

## 4. 5 个 `init-spec` 预设（`--preset`）

`ab`、`s1_acceptance`、`intel`、`tp_quality_probe`、`long_context`。

## 5. `conversation_replay` 关键 `extra_params`

- 默认合成：`sessions`（8）、`turns_per_session`（4）、`seed`（42）、`system_prompt`。
- trace 回放：`trace_path`（本地 JSONL / OTel GenAI trace）或 `trace_records`，以及 `repeat`（是否循环）。

## 6. 多会话独立长前缀 `extra_params`（DP / Cache-Aware Router 压测）

- `kv_cache_eviction_thrash`：支持 `pool_count`（`2–64`，默认 `3`）与 `shared_prefix_ratio`（`0.30–0.95`，默认 `0.80`），每个前缀池使用独立内容盐值与池级 `user_id`（`kve_pool_XX`），可在 Web UI 单原子「调参」中直接配置 `独立前缀池数` 与 `前缀复用比例`。
- `coding_long_horizon`：新增 `session_prefix_mode`（`shared_root` 默认 | `per_session` 每会话独立长前缀）、`shared_prefix_ratio`（`0.10–0.95`，默认 `0.65`）、`shared_system_tokens`（`0–32768`，默认 `0`，仅 `per_session` 模式下置于最前端）、`context_growth_mode`（`fixed_budget` 默认定长预算 | `snowball` 真雪球逐轮累加历史 `messages`）与 `turn_delta_tokens`（默认 `(prompt_tokens - root_tokens) // turns_per_user`），支持模拟“少量公共 System Prompt + 每会话各自独立长上下文 + 逐轮雪球前缀累加”的多 Rank 真实负载；并发因果会话由 `causal_scheduler` 将虚拟 `sessions` 与 `concurrency` 解耦，`tool_pause_ms` 思考停顿期立即释放活跃 HTTP 并发槽位，并在 Web UI「长程编码多轮会话」调参面板直接暴露。
- **工作负载真实度与长度校准策略（`execution_policy` / `suite_spec` / `extra_params`）**：`input_range_ratio`（`0.0..0.95`，在 `[prompt_tokens*(1-r), prompt_tokens*(1+r)]` 内确定性随机采样）、`output_range_ratio`（`0.0..0.95`，在 `[max_tokens*(1-r), max_tokens*(1+r)]` 内确定性随机采样）、`prompt_length_calibration`（`off` 默认 | `auto` 发压前调用 `POST /tokenize` 动态校准 `chars_per_token`，`404`/超时自动回退 `code=3.0` / `cjk=1.8` / `prose=4.0` 并写 `extra.token_calibration`；Study `ComparabilityGuard` 对跨臂校准漂移 `> 5%` 或来源不一致输出 `COMPARABILITY_CALIBRATION_MISMATCH` 告警）、`chars_per_token_override`（`0.5..12.0` 显式覆写）。

## 7. SSE 计量、思考控制与预热 `extra_params`

- `include_usage`：流式 OpenAI-compatible 请求默认注入 `stream_options.include_usage=true`，优先用服务端 `usage.completion_tokens`、`usage.completion_tokens_details.reasoning_tokens`、`usage.generation_duration` 计算 TPOT、TPS 与思考占比；设为 `false` 可关闭注入以兼容特殊网关。
- `chat_template_kwargs`：按阶段透传并合并到请求体，例如 `{"enable_thinking": false}` 可关闭思考模型的长 CoT；`tool_call_gate` 与 `structured_json_constrained` 默认关闭思考，可用 `disable_thinking: false` 恢复。
- `warmup_requests`：先发送不计入指标的合成预热请求（独立于正式测量 prompt 和前缀）；`prefix_cold_warm_pair` 的 warm 阶段默认预热 2 次以预热引擎，测量期共享前缀是否命中以响应 `usage` 的 cache-hit 证据为准。
- 正文与 `reasoning_content` 分开计量：`content_empty`、tag leak、工具调用与 JSON Schema 校验只看最终正文，`reasoning_tokens_ratio` 单独统计思考 token。

## 8. 单路性能测试模式（`intensity="single_stream"` 与 `concurrency_steps`）

- **一键单路模式**：在 `POST /v1/experiments/compose` 传入 `intensity="single_stream"`（CLI `--single-stream`，Web UI 压测强度「单路 c=1」），保持现有配方默认阶段不膨胀：全部非 `env_probe` / `cache_cleanup` 探活与清缓存阶段锁定为 `concurrency=1` 并写入 `extra_params.single_stream=true`，纯并发阶梯原子（`goodput_concurrency_sweep`、`spec_decode_code_edit`）自动折叠为单一 `c=1` 基线阶段；`spec_c1` 模板已设置 `allow_concurrency_scaling=false`，在 `heavy` 档位下也保持 `c=1`。
- **8 个编码与基准原子支持 `concurrency_steps`**：`baseline_smoke`、`goodput_concurrency_sweep`、`context_length_ladder`、`prefix_cold_warm_pair`、`reasoning_cot_asymmetric`、`coding_multiturn_session`、`coding_branching_tree`、`spec_decode_code_edit`。展开后的显式档位锁定 `allow_concurrency_scaling=false`，不会被 `intensity` 二次缩放；`prefix_cold_warm_pair` 与 `context_length_ladder` 在多档 `concurrency_steps` 下做正交成对展开（保持 Cold→Warm 相邻）。
- **编码多轮/树形单路串行语义**：`concurrency=1` 时，`coding_long_horizon` 按单活跃会话连续生成全部轮次后再切下一会话，因果队列 Worker（`httpx` / `urllib`）连续消费完单个会话/分支的全部轮次后才取下一个组，避免跨会话穿插挤占 KV 缓存；`coding_multiturn_session` 在 `c=1` 下默认 `tool_pause_ms=0`（显式覆写值会被保留）。
- **四引擎单流指标口径**：`httpx` 与三外部引擎（`evalscope` / `sglang_bench` / `vllm_bench`）在 `concurrency=1` 且有成功请求时均输出 `single_stream_tps` 与 `extra.single_stream_summary`（`concurrency`、`decode_tps`、`e2e_output_tps`、`ttft_p50_ms`、`tpot_p50_ms`；`httpx` 另含剥离轮间停顿后的 `active_output_tps` 与 `prefill_tps_p50`）。`extract_single_stream_tps` 优先取 `concurrency=1` 阶段的峰值；报告渲染输出 `SingleStream=<val> tok/s`。

## 9. 自定义多阶段列表（`overrides.<atom_id>.stages`）

- 任意非工具原子（除 `env_probe_and_liveness`、`cache_cleanup` 固定 1 阶段外）支持在 `overrides.<atom_id>` 下传入显式 `stages` 数组（长度 `1..32`），逐阶段独立指定 `stage_label`、`concurrency`、`num_requests`、`prompt_tokens`、`max_tokens`、`duration_sec`（仅非因果/非双流/非采集吞吐原子支持 `> 0`；显式 `0` 可清除继承时长）、`estimated_duration_sec`、`template_suffix` 与 `extra_params`（如 `shared_prefix_ratio`、`phase`、`request_rate`）。
- 显式 `stages` 优先级高于默认模板、`intensity` 缩放及顶层标量并发/请求数/时长，自动生成并去重阶段后缀，同时保留顶层原子级 `engine` 与公共 `extra_params`（如 `slo_ttft_ms`/`slo_tpot_ms`/`turns_per_user`）作为各阶段共享底色；既有标量覆盖、`atom_id.stage_suffix` 与 `concurrency_steps` / `context_lengths` / `prefix_ratios` 保持完全兼容。
- **开环防协调遗漏与稳态时间窗策略（`execution_policy`）**：`open_loop_max_in_flight`（`1..65535`）、`open_loop_cap_by_concurrency`、`open_loop_unbounded`（`vllm_bench`/`sglang_bench` 仅在 `request_rate > 0` 时省略 `--max-concurrency`）、`steady_state_window_mode`（`off` / `trim_pct` / `full_concurrency`，`trim_pct` 须配合 `steady_state_trim_pct > 0`）、`steady_state_trim_pct`（`0.0..0.35`）、`enable_soak_checkpoint`（将非 soak 吞吐阶段强制接入 24h 检查点与流式落盘）。
