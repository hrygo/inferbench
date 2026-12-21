---
name: inferbench-loadgen
description: 为 InferBench 实验选择双模发压路径（remote / local_agent）、四种压测引擎（httpx / evalscope / sglang_bench / vllm_bench）、内置 Profile 与离线参数边界。在设计实验阶段矩阵、核验外部压测器就绪度、配置高并发多进程池或排查离线 tokenizer/dataset 约束时使用；不负责节点扩容或离线判分。
---

# InferBench 双模 × 四引擎发压路由指南

指导 Agent 在调用 `POST /v1/experiments/plan` 前正确组合 `load_mode × engine × profile`，避免因网络拓扑、离线依赖缺失或 GIL 瓶颈导致实验失败或口径失真。

`httpx` 发压由独立 `inferbench` 包提供；控制机安装 `[control]`，被测节点代理安装 `[agent]`，外部压测器按 `build-kit` 便携包或节点原生工具链边界准备。

## 1. 发压模式选择（`load_mode`）

| 模式 | 路径 | 适用场景 |
|---|---|---|
| `remote` | 控制机 → 目标 URL（网关/Router/PD/目标地址） | 跨机吞吐、AI Gateway、PD 分离入口、多节点快速回归 |
| `local_agent` | 控制机下发 → 被测机 Node Agent → `127.0.0.1:<port>` | 消除局域网跳数抖动、单机回环基准、调用本机原生外部压测器 |

## 2. 四引擎路由（`engine`）

| 引擎 | 运行形态 | 适用 Profile / 场景 |
|---|---|---|
| `httpx`（默认） | 内置异步 SSE 引擎（`worker_processes >= 1`） | 定制门禁、session-affinity A/B、长上下文消融、Parity、5 维智力采集、TP 探针 |
| `evalscope` | `bundle_kind=portable`（客户端层，免 Torch） | 标准吞吐扫描、多轮与 SLA 评估 |
| `sglang_bench` | `bundle_kind=portable`（客户端层，免 Torch） | SGLang `random-ids` 基准压测 |
| `vllm_bench` | `bundle_kind=native`（需目标机匹配 Torch/GPU 栈） | vLLM 原生基准压测 |

## 3. 原子实验与 Profile 清单（复用优先）

- **19 个原子实验 + 7 套组合场景模板**：通过 `inferbench atoms list` / `GET /v1/catalog/atoms` 查询，通过 `inferbench compose --engine auto` / `POST /v1/experiments/compose` 按可用外部引擎优先自动路由，缺失时回退至 `httpx`。
- **内置零压测探活阶段**：`env_probe`（校验 Node Agent 存活、`/v1/models` 探活、HBM/RAM 基线遥测与可选 S0 预检）。
- **核心内置 Profile（24 个）**：
  - `smoke`：基准冒烟（低并发快速验证首字与非空正文）。
  - `ab`：多 Worker `session-affinity` / `round-robin`，支撑 S1 `2×TP4 vs 1×TP8` 六项门禁判胜。
  - `prefix_cold_warm` / `prefix_ratio_matrix`：冷热前缀缓存对拍与 0%/50%/85% 前缀共享率矩阵。
  - `coding_long_horizon` / `coding_branching_tree`：长程编码多轮会话（支持 `tool_pause_ms`）与共享代码库树形分支。
  - `spec_decode_code_edit`：高可预测代码 diff/补全负载，评估投机解码加速与高并发拐点。
  - `long_context` / `prefill_decode_interference`：长上下文阶梯与双流 P/D 干扰（`bg_decode` vs `burst_prefill`）。
  - `heavy_tail_replay`：重尾分布回放。
  - `tool_call_gate` / `tp_quality_probe` / `parity` / `intel`：JSON Schema 工具调用门禁、TP 探针、DSpark Parity 与 5 维综合智能评测。
  - `conversation_replay`：确定性多轮会话回放。默认按 `extra_params.sessions`（8）、`turns_per_session`（4）、`seed`（42）与 `system_prompt` 合成；`extra_params.trace_path` 指向本地 JSONL（或 `trace_records`）可回放 OTel GenAI trace，`repeat` 决定是否循环；同一 session 保留历史前缀并做 session 路由。
  - `soak`、`embedding_rerank`、`prefix_cache_zipf`：长稳压测、向量/重排吞吐与 Zipf 前缀访问分布。
  - `reasoning_cot_asymmetric`、`kv_cache_eviction_thrash`、`rag_shared_knowledge_qa`：深度推理长 CoT 非对称负载、KV 驱逐抖动与 RAG 共享知识库问答。
  - `poisson_burst_arrival`、`structured_json_constrained`、`soak_endurance`：开环泊松突发到达、嵌套 JSON Schema 约束解码与支持 24h 无人值守漂移监控的浸泡压测。

`env_probe` 是零压测探活专用阶段，不在上述 24 个 `BUILTIN_PROFILES` 中，但 `plan` 接受 `engine=httpx` 的 `profile=env_probe`。

## 4. 规划前检查清单

1. **检查外部工具就绪度**：
   - `load_mode=remote`：在控制机运行 `inferbench toolchain status --require evalscope --require sglang_bench`（按需追加 `--require vllm_bench`）。
   - `load_mode=local_agent`：调用 `inferbench api nodes` 核对目标算力节点的 `capabilities.external_runners` 与 `capabilities.external_runner_versions`。
   - 缺失或版本不匹配会在 `plan` 阶段被拦截。
2. **严守离线输入边界**：
   - 外部适配器默认使用离线合成/随机负载并设置 Hugging Face 离线环境变量。
   - 需要精确 token 计数时，在 `extra_params.tokenizer_path` 传入**目标机本地目录**。
   - EvalScope 需要本地数据集时，同时传入 `extra_params.dataset` 与 `extra_params.dataset_path`。
   - 仅在用户明确批准联网下载时才允许设置 `allow_tokenizer_download=true` 或 `allow_dataset_download=true`。
   - 便携客户端限制：`sglang_bench` 便携包仅支持 `dataset_name=random-ids`（ShareGPT/自定义/trace 需原生安装）；`evalscope` 便携包支持合成 prompt 与本地 tokenizer（复杂评测集需原生依赖）。
3. **高并发发压机检查**：
   - 确认控制机/发压机文件描述符上限 `ulimit -n >= 65535`（`httpx_engine.check_open_file_limit()`）。
   - 高并发压测可在阶段参数指定 `extra_params.worker_processes > 1` 启用 `ProcessPoolExecutor` 分片绕开 GIL（受限沙箱环境会自动回退单进程）。
4. **隐私与落盘红线**：逐请求明细仅记录 `template_id`、`prompt_sha256`、`prompt_tokens` 与延迟指标，**严禁落盘 256K 原始 prompt 正文**。
