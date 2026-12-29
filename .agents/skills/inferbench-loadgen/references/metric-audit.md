# 实验导出快照：并发与性能口径审计

适用：收到 `inferbench.mirror.v2` 离线镜像（或兼容旧 `inferbench_export_*.tar` / `handback_v2_*.tar.gz`）或已展开的 `run.json` / `requests.jsonl.gz` / `telemetry.jsonl.gz`，需要复核并发拐点、吞吐、延迟或判断瓶颈在客户端还是服务端时。本技能负责指标口径与读数归因；`STAGE_EXECUTION_ERROR` / `ErrorEnvelope` 失败分层转 `inferbench-qa`，证据仓入库和判分转 `inferbench-analysis`。

## 1. 先确认快照范围与可回答的问题

- 只看授权范围内的文件；解包到临时目录，核对 `manifest.json` 的 schema、文件 SHA-256 与大小。不要直接写运行态 `inferbench.db` / `telemetry.db`。
- 读取 `experiment.json` 的 plan notes、`execution_policy`、`intensity` 与每个 stage 的 `stage_name` / `status` / `warnings`；读取 `run.json`、`checkpoint.json` 与 metrics/evidence 位置。
- `run.status == RUNNING`、存在 RUNNING stage 或 `summary` 为空时，这是中途快照，只能分析已落盘窗口，不能外推为完整实验或 24h 结论。
- 不把 `checkpoint.completed_stage_count` 当成功数；它与 `run.json` 中 stage `status` 可能不一致，成功/失败数要以 stage 终态计数。
- 外部引擎可能只有聚合输出没有逐请求 trace；明确标注“聚合值/无逐请求证据”，不要把缺失 trace 当零延迟或零并发。

## 2. 并发名实核对

1. 列出 plan、metrics 与 stage 中的 `concurrency`，再看 trace 的 `ts_start_ns` / `ts_end_ns`：按时间扫描 `+1` / `-1` 计算 max in-flight。
2. 对齐 `intensity` 倍率：当前原子目录的缩放规则为 `single_stream`（固定非 `env_probe` / `cache_cleanup` 探活与清缓存阶段 `concurrency=1`、`sample_scale=0.5`，并折叠纯并发阶梯原子为单一 `c=1` 阶段）、`quick=0.5`、`standard=1`、`heavy=2`（后三者按倍率缩放允许缩放的并发与 `num_requests`）。`spec_c1` 与通过 `concurrency_steps` 展开的显式档位均标记 `allow_concurrency_scaling=false`（例如 `heavy` 下 `*_c1` 仍保持 `*_c1` 不被放大）。仍以 plan/metrics 的 `concurrency` 与 trace 复算为准。
3. 对每个有 trace 的 httpx stage 比较 `max_in_flight` 与 `metrics.concurrency`；若全部相等，说明客户端发满了计划并发，问题在命名/报告口径或服务端处理，而不是少发。若不等，核对 worker 分片、超时截断与 trace 覆盖范围。
4. 报告同时写 `stage_name`、plan/metrics 实际并发与 trace max in-flight；需要回溯模板并发时按原子目录与强度倍率核对。拐点图以实际并发为横轴。

## 3. warmup 与 cold/warm 口径

- 当前 httpx 实现中，`warmup_requests > 0` 会生成合成 warmup probe：只保留模型/生成参数，消息内容替换为按长度生成的独立文本，不复用正式测量 prompt 或测量前缀；其并发受 `spec.concurrency` 限制。warmup 不写 trace、不计入请求/token 汇总，也不预置测量前缀缓存；耗时单列在 `extra.warmup_sec`。
- 测量窗口取测量段第一条 trace 的 `ts_start_ns` 到最后一笔的 `ts_end_ns`；`wall_sec`、`agg_output_tps = total_out_tokens / wall_sec` 与 `goodput_rps = compliant / wall_sec` 共享同一 trace span（不足 1ms 或没有 trace 时回退到测量段单调时钟）。`warmup_sec` 不计入分母。
- cold/warm 不由 planned 的 `is_cold`、计划序号或 template 名推导：只使用响应 `usage` 提供的真实 cache-hit 证据（`prompt_tokens_details.cached_tokens`、`input_tokens_details.cached_tokens`、`prompt_cache_hit_tokens` 等），每条 trace 记录 `cache_hit_tokens` 与 `cache_hit_rate`。`cached_tokens == 0` 记 cold，`> 0` 记 warm；无 usage 证据的 trace 计入 unknown 且不进入 `ttft_cold_p95_ms` / `ttft_warm_p95_ms`。`extra.cold_warm_evidence` 给出 cold/warm/unknown 计数，只有 cold/warm 都有证据时才产生 `cold_vs_warm_speedup`。
- 旧版本落盘的 `requests.jsonl.gz` 若不含 `cache_hit_tokens` 字段，回溯重算时将按“无证据”处理，不产生 `cold_vs_warm_speedup`。

## 4. 指标语义核对

| 指标 | 必须核对的分子/分母与边界 |
|---|---|
| output TPS | `total_out_tokens` 除以真实测量窗口；确认 token 来自 usage 还是 chunk 估算；如存在 `extra.traces_truncated_from_ram`，顶层汇总来自 `LiveAccumulator` |
| goodput | 合规请求数除以同一测量窗口；TTFT 优先按 `scheduled_ttft_ms`（回退 `ttft_ms`）判定并标注 `ttft_slo_basis`；合规判据与 `ignore_criteria` 等执行策略分开记录 |
| 开环到达与双口径 TTFT | `extra.open_loop_pacing` 核对 `scheduled_arrival_rps`、`achieved_dispatch_rps`、`rate_throttled`（对比调度率与 50ms 抖动裕度）及 `open_loop_max_in_flight` / `in_flight_policy`；`client_queue_delay_ms` 仅计首次派发前排队，失败请求 `server_ttft_ms` / `scheduled_ttft_ms` 为 `null` |
| 稳态窗口与置信分级 | `extra.steady_state_summary` 核对 `effective_mode`（`full_concurrency` / `trim_pct` / `fallback_full_span` / `skipped_stream_truncated`）、`full_concurrency_duty_ratio` 与 `degraded_reason`（开环 `full_concurrency` 自动回退 `trim_pct`，并发占位含有效非 2xx 请求）；同时核对 `extra.sample_confidence`（`smoke` `<20` / `indicative` `20..99` / `stable` `>=100`） |
| SLO 拐点搜索 | `extra.slo_knee_search` 区分 `knee_attainment_ci95`（最高通过 RPS）与 `best_step_attainment_ci95`（最高 Goodput 步），留意 `low_resolution_warning`、`client_throttled_warning` 与 `status="client_throttled"`；`open_loop_pacing.scope` 注明 `best_step`/`last_probe` |
| TTFT / TPOT / ITL | 先看 `timing_basis`、`tpot_basis` 等字段；`chunk_approx` 是近似，`itl_p95_ms=null` 表示未测而不是 0；流式 finish/length 截断需单列 |
| 质量与可用性 | 阶段 `PASS` 只代表所打印的门禁项通过，不能推出答案完整、工具调用有效或 schema 正确；`ignore_criteria=true` 是显式选择放行，不应误报为质量门禁 bug，但需注明“仅安全检查，质量未门禁”及实际错误计数 |

- 至少核对 finish reason、空 content 数、达到 max_tokens 的请求数、结构/工具校验率、错误码；当高并发层所有请求均耗尽 max_tokens 或 content 为空时，吞吐不能称为“可用答案吞吐”。
- 若某阶段 `tool_call_valid_rate`、`schema_valid_rate` 等偏低但阶段 PASS，检查该阶段放行策略是否显式忽略质量条件，并把它作为结论限制，而不是擅自归因为质量门禁失效。

## 5. 客户端与服务端归因边界

1. 客户端侧先看 trace 的 max in-flight、HTTP status、`error_code`、超时/回退与 worker 配置；若 5xx/客户端超时为零且 in-flight 等于设定并发，才有依据排除“明显少发”。
2. 服务端侧读 stage metrics 中的 `service_telemetry`：`engine_running_requests`、`queue_depth`、KV/cache 命中、显存与卡利用率，比较排队/利用率何时与延迟跃升同时发生。要说明相关性不是单独因果证明。
3. 顶层 `cache_hit_rate` 可能为空，但 `metrics.extra.service_telemetry.members[]` / 各节点里可能有 engine cache 指标；做扇出/多节点诊断时查嵌套成员，避免据顶层 null 断言没有缓存数据。
4. 若没有启用 `measure_event_loop_lag` 或没有客户端 CPU/事件循环证据，不能宣布客户端无上限，只能写“未证伪客户端瓶颈”；需要定性时建议重跑开启该选项或跑客户端压测上限脚本。

## 6. 失败、重试与外部引擎分诊

- 阶段 `FAILED` 时先读 `error.layer` / `error.code` / `error.retryable` 与 `stages/<stage>/external_raw/` 日志，再区分：外部引擎在发请求前就失败、已产生成功聚合结果但聚合/后处理抛异常、客户端超时/OOM。不要仅凭 run 状态判断压测是否发出。
- 不要用 `retry_count` 单独证明发生多次重试；核对外部日志中的尝试次数、时间戳与实际错误，部分失败路径会记录配置上限而非实际次数。
- 外部引擎的自动语义路由只表示“该引擎支持此原子语义”，不等于运行时依赖齐备：`sglang_bench` 与 `vllm_bench` 需要 `extra_params.tokenizer_path`/`tokenizer`（或显式 `allow_tokenizer_download=true`）；若 `model` 是本地路径，还需在执行主机可见且目录内含 tokenizer 文件。缺失时 auto 会跳过该候选并改用下一个语义合格引擎；显式指定则在 compose/plan 前置校验报可操作错误，适配器不会启动外部进程。`evalscope` 仍需满足 dataset/prompt 约束。核对 plan 的 `extra_params` 与 stderr。
- 聚合层 `normalized.retracted_delta=None` 等空值导致整段失败已在仓库 issue 中跟踪时，引用该 issue 而非另开重复项；只记录该快照的复现证据。

## 7. 交付格式与脱敏

- 表格列出 stage、实发并发、trace 复算值、原始报告值、差异与证据文件；明确区分“代码/实测确认”“合理假设”“缺少证据”。
- 输出前移除或占位化真实内网 IP、主机/节点名、内部域名、真实服务/集群 ID、模型本地路径和凭据；Issue 只用 `<node>`、`<model>`、`<local-model-path>` 等占位符。
- 质量放行选择、未完成快照、客户端归因未决项分别列在限制部分，不用它们替代代码缺陷证据。
