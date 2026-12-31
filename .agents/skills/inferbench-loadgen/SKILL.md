---
name: inferbench-loadgen
description: InferBench 双模四引擎发压路由与指标口径审计：选择 `remote`/`local_agent` × 四引擎与 25 Profile / 27 原子 / 9 配方，排查离线输入边界，并复核导出快照并发/吞吐/延迟口径；不负责节点扩容或入仓判分。
---

# InferBench 双模 × 四引擎发压路由指南

指导 Agent 在调用 `POST /v1/experiments/compose` 或 `POST /v1/experiments/plan` 前正确组合 `load_mode × engine × profile`，避免因网络拓扑、离线依赖缺失或 GIL 瓶颈导致口径失真。

> **远程执行（HTTP API 单真源，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL` 与**自己的个人 Token** `INFERBENCH_TOKEN`；请求头带 `X-Cluster-Token: $INFERBENCH_TOKEN`（或 `Authorization: Bearer $INFERBENCH_TOKEN`）与 `X-Actor: dsh_agent`。先读包内 `tool_contract.json`（或 `GET /v1/agent/manifest`）。

## 1. 发压模式（`load_mode`）与四引擎（`engine`）

| `load_mode` | 路径 | 适用场景 |
|---|---|---|
| `remote` | 控制机 → 目标 URL（网关/Router/PD/地址） | 跨机吞吐、AI Gateway、PD 分离入口、多节点回归 |
| `local_agent` | 控制机 → Node Agent → `127.0.0.1:<port>` | 消除局域网跳数抖动、单机回环基准、调用本机原生外部压测器 |

| `engine` | 运行形态 | 适用场景与边界 |
|---|---|---|
| `httpx`（默认） | 内置异步 SSE 引擎（`httpx2` 主路径 + stdlib `urllib` 回退，`worker_processes >= 1`） | 零外部依赖，支持全量 25 Profile、27 原子完整语义、门禁、A/B、长上下文、CoT、P/D 传输、SLO 拐点搜索、多 LoRA、网关 `session_aware` KV 粘性、24h 浸泡、臂间缓存清理与真实 `/v1/embeddings` `/v1/rerank`；支持 `input_range_ratio` / `output_range_ratio`（`0.0..0.95` 确定性随机种子采样）、预发压零依赖 `POST /tokenize` 自动校准 `prompt_length_calibration="auto"`（`2.0s` 超时，404/超时无感回退 `code=3.0` / `cjk=1.8` / `prose=4.0` 领域启发式并写 `extra.token_calibration`）与 `chars_per_token_override`，`coding_long_horizon` 支持 `context_growth_mode="snowball"` 真雪球多轮前缀递增与信号量解耦 `causal_scheduler`（`tool_pause_ms` 思考期释放 HTTP 并发槽位）；`request_rate > 0` 采用单调累加 `OpenLoopSchedule` + 弹性 FD 安全 `open_loop_max_in_flight`（优先级：`open_loop_max_in_flight` → `single_stream` → `open_loop_unbounded` → `open_loop_cap_by_concurrency` → `elastic_fd_safe`，低 FD 自动钳位；`urllib` 回退上限 `256`）消除协调遗漏（Coordinated Omission），经 `OpenLoopPacingCollector` 输出双口径 `server_ttft_ms` / `scheduled_ttft_ms` / `client_queue_delay_ms` 与 `extra.open_loop_pacing`（`rate_throttled`）；支持 `open_loop_overload_policy`（`queue` 默认排队 vs `shed_counted` 满槽即时卸载并计入 `omitted_arrival_count` / `CLIENT_OVERLOAD_SHED`，瞬断重试退避期间自动释放 `in_flight_sem` 槽位）；支持 `steady_state_window_mode`（`off` / `trim_pct` / `full_concurrency`，开环自动回退 `trim_pct`，`.jsonl.gz` 落盘流执行两遍流式精确扫描、无落盘 `>50k` 长跑启用 1s 分桶 `TimeBucketSteadyStateAggregator` 有界内存聚合）输出 `extra.steady_state_summary`（含 `full_concurrency_duty_ratio`），通用吞吐阶段 `duration_sec` 与 24h soak 检查点解耦（`enable_soak_checkpoint=true` 可显式开启；`duration_sec > 0` 或稳态窗开启时 `auto` 自动落回 `httpx`）；默认 `stream_options.include_usage=true`（服务端 400/422 拒绝时自动降级重试不中断），输出 `token_count_source`、`prompt_token_source`、`token_length_audit`（偏差 `> ±15%` 告警）、`timing_basis` 与 `extra.sample_confidence`（`smoke` / `indicative` / `stable`）；`prefix_warm` 支持共享前缀屏障预热（`prefix_prime_barrier`）；高并发（`c >= 16` 或 `request_rate >= 10`）默认启用有界蓄水池 `EventLoopLagMonitor` 并在饱和时输出 `client_saturation_warning`；多进程预热与 `prefix_prime_barrier` 前置至主进程执行，支持开环预计算轮转/泊松叠加分片与非 soak `duration_sec > 0` 多进程共享屏障扩容（受限回退单进程时写 `multiprocess_downgraded_reason`） |
| `evalscope` | `bundle_kind=portable`（客户端层，免 Torch，锁定 `1.16.0`） | 经语义验证：`baseline_smoke`、`context_length_ladder`；对不兼容原子显式指定会在 `compose`/`plan` 阶段严格拒绝；`ignore_eos=true` 经 `--extra-args '{"ignore_eos": true}'` 透传；`dataset="random"` 时 `input_range_ratio` / `output_range_ratio` 分别映射为 `--min-prompt-length`/`--max-prompt-length` 与 `--min-tokens`/`--max-tokens` |
| `sglang_bench` | `bundle_kind=portable`（客户端层，免 Torch，锁定 `1.0.1`） | 经语义验证：`context_length_ladder`（`random-ids`）；对不兼容原子显式指定会在 `compose`/`plan` 阶段严格拒绝；SGLang 默认忽略 EOS，显式 `ignore_eos=false` 时传 `--disable-ignore-eos`（并在结果 `extra` 标注 `ignore_eos_effective`）；`input_range_ratio` / `output_range_ratio` 经 `1 - r` 换算为 SGLang 下界乘子 `--random-range-ratio`（单侧区间 `[L*(1-r), L]`，非对称取极大并写 `extra.warnings` 与 `sglang_cli_random_range_ratio`）；`open_loop_unbounded=true` 且 `request_rate > 0` 时不传 `--max-concurrency` |
| `vllm_bench` | `bundle_kind=native`（需目标机匹配 Torch/GPU 栈，锁定 `0.35.0`） | 经语义验证：`context_length_ladder`、`goodput_concurrency_sweep`；对不兼容原子显式指定会在 `compose`/`plan` 阶段严格拒绝；显式 `ignore_eos=true` 时传 `--ignore-eos`；`input_range_ratio` / `output_range_ratio` 映射为标量 `--random-range-ratio`（非对称取极大并写 `extra.warnings`）；`open_loop_unbounded=true` 且 `request_rate > 0` 时不传 `--max-concurrency` |

### 引擎语义能力矩阵与 `auto` 路由护栏

- `engine="auto"`（默认）严格按 27 原子 × 4 引擎语义能力矩阵（`GET /v1/catalog/atoms` 返回 `engine_capability_matrix` 与 `atom_engine_matrix`）路由：**仅经语义验证的原子**（`baseline_smoke`、`context_length_ladder`、`goodput_concurrency_sweep`）在外部引擎就绪时自动选用外部引擎；其余 24 个语义特化或内置传输原子（如 `env_probe_and_liveness`、`cache_cleanup`、冷热前缀、网关 Session 粘性、树形分支、P/D 干扰、分离式 P/D 传输、SLO 拐点搜索、多 LoRA 切换、Parity、工具调用、结构化 JSON、CoT 门禁等）固定留在 `httpx`，防止静默降级为通用随机发压。
- 多原子组合场景推荐仅使用 `engine="auto"`（按原子最佳）或 `engine="httpx"`（统一内置 `httpx`）；如需对支持多引擎的单个原子切换引擎，可通过 `overrides[atom_id].engine` 指定兼容引擎。
- 若人工或 API/CLI 显式指定不支持该原子语义或 profile 的外部引擎，`compose`/`plan` 会在规划期直接抛错拒绝（HTTP `400`），避免运行期 `LoadGenRouter` 崩溃或静默失真；`env_probe_and_liveness` / `env_probe` 仅接受 `auto` 或 `httpx`，全局 `engine` 与 `overrides[atom_id].engine` 对显式外部引擎均在 compose 阶段对称拒绝。对于既有历史归档中已落盘的 `semantic_scope: "generic"` 证据，离线门禁仍强制降级为 `WARN` / `GENERIC_ONLY`、`atomic_semantic_passed=false`。

## 2. 实验资产规模（复用优先）

- **25 个内置 Profile**（另加零压测探活 `env_probe` 与 `cache_cleanup`，与 27 个原子实验达成 100% MECE 一一映射；历史别名 `soak`→`soak_endurance`、`tp_quality_probe`→`tool_call_gate`、`prefix_cache_zipf`→`kv_cache_eviction_thrash` 仅作受控兼容并输出弃用告警）：覆盖冒烟、A/B、冷热前缀与共享矩阵（统一 `c=4, n=16`）、长程编码与多层树形分支（支持 `root_warmup_barrier`）、投机解码（独立上下文 + `/metrics` 接受率）、真双流 P/D 干扰、重尾回放（支持 Mooncake `trace_path`）、原生 OpenAI `tools` 工具调用门禁（支持文本回退）、数值 Parity（两侧 top-5 并集对称 KL、`top5_overlap_rate`/`logprobs_coverage` 与步数缺失诊断，无可比 pair 时 KL 为 `null`；突发挂起计数）、智能评测（统一 500 题，默认 30 题按 8 维分层抽样，可运行全量）、真实 `/v1/embeddings` 与 `/v1/rerank` 协议、确定性 `conversation_replay`（支持 OTel GenAI JSONL trace）、深度推理 `reasoning_cot_asymmetric`（默认 `max_tokens=4096`）、`kv_cache_eviction_thrash`（支持 `pool_distribution=zipf`）、`rag_shared_knowledge_qa`（`user_id` 绑定 `doc_idx` + `doc_distribution=zipf`）、`poisson_burst_arrival`（Gamma `burstiness` + 解耦 `length_jitter`）、`structured_json_constrained`（默认严格 `json_schema`）、24h 漂移监控 `soak_endurance`、分离式 `disaggregated_pd_transfer`、统计级序贯 `slo_knee_point_finder`（默认 `probe_requests_per_step=20`，支持倍增粗精探索、Wilson 95% CI 序贯早停与按批加样 `max_probe_requests_per_step`、可选 `step_cooldown_sec` 排队冷却隔离，以及收敛后在 `knee_rps` 上执行独立 `n >= 100` `stable` 确认步作为顶层指标真源；关键失败步限流时 `status="client_throttled"`，确认步未达标时 `status="confirmation_failed"`）及 `multi_lora_adapter_switch`、`router_session_affinity`（面向 `sgl-router --policy session_aware` 与自定义 `--session-id-header`）。
- **27 个原子实验（11 大类）+ 9 套场景配方 + 5 个 `init-spec` 预设**。支持通过 `execution_policy.cache_cleanup_mode`（`off` / `between_stages` / `between_atoms` / `before_cold_stage`，首阶段前紧跟 `env_probe` 进入冷阶段时自动触发清理）或显式插入 `cache_cleanup` 原子完成臂间/阶段间推理缓存清理与冷却隔离，并通过 `cache_cleanup_cold_verification`（`off` / `lenient` / `strict`）严格区分「清缓存 HTTP 调用成功（`flush_status=ok`）」与「冷态已获权威证明（`cold_verification_status=verified|unverifiable|failed|not_requested`）」：`strict` 在冷阶段未获 `verified` 时前置阻断（`CACHE_COLD_STATE_UNVERIFIED`），`lenient` 保留原始阶段与 Trace 但标记 `cold_ab_eligible=false` 并从冷热加速比与 A/B 聚合中排除；支持 `intensity="single_stream"`（CLI `--single-stream`）一键锁定全部非探活/清理阶段为 `concurrency=1` 单路基线，并折叠纯并发阶梯；8 个编码与基准原子（`baseline_smoke`、`goodput_concurrency_sweep`、`context_length_ladder`、`prefix_cold_warm_pair`、`reasoning_cot_asymmetric`、`coding_multiturn_session`、`coding_branching_tree`、`spec_decode_code_edit`）均支持 `concurrency_steps` 动态网格（如 `[1, 4, 8]`）；所有非工具原子均支持通过 `overrides.<atom_id>.stages`（1–32 阶段）逐阶段自定义阶段数与独立参数（并发、请求数、Prompt/Max Tokens、`duration_sec`、标签与 `extra_params`）。完整明细与调优旋钮见 [references/profiles-atoms-recipes.md](references/profiles-atoms-recipes.md)。

```bash
# 查看目录与语义矩阵（本地仅需离线查看原子详情时可用 inferbench atoms show）：
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/catalog/atoms?category=kv_cache"
inferbench atoms show prefix_cold_warm_pair

# 组合规划（engine="auto" 仅对经语义验证的原子启用外部引擎，其余固定 httpx；完整参数见 tool_contract.json）：
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  -d '{"node_id":"<id>","recipe_id":"reasoning_model_eval","model":"<m>","engine":"auto","intensity":"standard","concurrency_scale":1.0,"sample_scale":0.5,"strict_policy":true,"create_draft":false}' \
  "$INFERBENCH_CONTROL_URL/v1/experiments/compose"
```

## 3. 规划前检查清单

1. **外部工具就绪度**：
   - `remote`：外部压测器运行在 Control Plane 主机，`plan` 阶段由控制面 fail-closed 校验；不可用时返回错误与 detail。若本机就是控制机，可用 `inferbench toolchain status --require evalscope --require sglang_bench`（按需追加 `--require vllm_bench`）自检；远程 Agent 无需本地 toolchain 检查。
   - `local_agent`：`GET /v1/nodes` 核对 `capabilities.external_runners` 与 `capabilities.external_runner_versions`。缺失或版本不匹配会在 `plan` 阶段 fail-closed 拦截。
2. **离线输入边界**：
   - 外部适配器默认离线合成/随机负载并设置 HF 离线环境变量。
   - `sglang_bench` / `vllm_bench` 的 tokenizer 前置条件：传目标机本地目录 `extra_params.tokenizer_path`（或 `tokenizer`）；缺失时 `auto` 会跳过该引擎，显式指定（全局或 `overrides[atom_id].engine`）会在 compose/plan 被拒。`model` 为本地路径时也会校验执行主机可见且含 tokenizer 文件，有效则自动以该目录作为 `--tokenizer`，无效则同样跳过/拒绝。EvalScope 本地数据集同时传 `extra_params.dataset` 与 `extra_params.dataset_path`。
   - 仅经人工明确批准后才允许 `allow_tokenizer_download=true` 或 `allow_dataset_download=true`。
   - 便携包限制：`sglang_bench` 便携包仅支持 `dataset_name=random-ids`；`evalscope` 便携包支持合成 prompt 与本地 tokenizer。
3. **高并发发压机与 `worker_processes` 选择规则**：
   - 确认发压机 `ulimit -n >= 65535`；按并发与发压机核数确定 `extra_params.worker_processes`（预留 1 核给 OS 与遥测，`usable_cpus = max(1, cpu_count - 1)`）：
     - 启用 24h 浸泡检查点（`soak_endurance` / `enable_soak_checkpoint=true`）：固定 `worker_processes = 1` 以保持单流 `.jsonl.gz` 与原子检查点一致；普通高吞吐开环（`request_rate > 0`）与非浸泡定时阶段（`duration_sec > 0`）均支持 `worker_processes > 1` 多进程分片扩容。
     - 闭环高并发吞吐扫描：`concurrency <= 32` 用 `1`；`33..128` 用 `min(2, usable_cpus)`；`129..256` 用 `min(4, usable_cpus)`；`> 256` 用 `min(8, usable_cpus)`（多进程分片 `httpx_multiprocess` 绕开 GIL，受限沙箱自动回退单进程）。
   - 可运行 `python3 scripts/bench_httpx_client_ceiling.py --worker-processes 1,2,4,8 --concurrencies 16,64,128` 实测目标发压机事件循环 lag 与吞吐拐点。
4. **隐私与落盘红线**：逐请求明细仅记录 `template_id`、`prompt_sha256`、`prompt_tokens` 与延迟指标，**严禁落盘 256K 原始 prompt 正文**（`FORBIDDEN_TRACE_BODY_KEYS`）。

## 4. 实验导出快照的事后口径复核

收到实验导出快照并询问并发拐点、吞吐/延迟失真或客户端/服务端归因时，按 [references/metric-audit.md](references/metric-audit.md) 做只读审计：先对齐 `stage_name`、实际并发与 trace 复算 max in-flight，再核对 intensity/warmup/goodput 口径；外部引擎失败按 `inferbench-qa` 的 `ErrorEnvelope` 流程分诊，需要入库/判分再转 `inferbench-analysis`。交付时把原始报告值、复算值、确定证据与未证实的假设分开，并对 Issue/报告脱敏。
