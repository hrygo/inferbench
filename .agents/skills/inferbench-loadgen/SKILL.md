---
name: inferbench-loadgen
description: 为 InferBench 实验选择双模发压路径（remote / local_agent）、四种压测引擎（httpx / evalscope / sglang_bench / vllm_bench）、24 个内置 Profile（+ env_probe）、19 个原子实验、7 套场景配方与离线输入边界。在设计实验阶段矩阵、核验外部压测器就绪度、配置高并发多进程池或排查离线 tokenizer/dataset 约束时使用；不负责节点扩容或离线判分。
---

# InferBench 双模 × 四引擎发压路由指南

指导 Agent 在调用 `inferbench api compose` 或 `plan` 前正确组合 `load_mode × engine × profile`，避免因网络拓扑、离线依赖缺失或 GIL 瓶颈导致口径失真。

## 1. 发压模式（`load_mode`）与四引擎（`engine`）

| `load_mode` | 路径 | 适用场景 |
|---|---|---|
| `remote` | 控制机 → 目标 URL（网关/Router/PD/地址） | 跨机吞吐、AI Gateway、PD 分离入口、多节点回归 |
| `local_agent` | 控制机 → Node Agent → `127.0.0.1:<port>` | 消除局域网跳数抖动、单机回环基准、调用本机原生外部压测器 |

| `engine` | 运行形态 | 适用场景与边界 |
|---|---|---|
| `httpx`（默认） | 内置异步 SSE 引擎（`worker_processes >= 1`） | 零外部依赖，支持全量 24 Profile、门禁、A/B、长上下文、CoT、24h 浸泡 |
| `evalscope` | `bundle_kind=portable`（客户端层，免 Torch） | 标准吞吐扫描、多轮与 SLA 评估 |
| `sglang_bench` | `bundle_kind=portable`（客户端层，免 Torch） | SGLang `random-ids` 基准压测 |
| `vllm_bench` | `bundle_kind=native`（需目标机匹配 Torch/GPU 栈） | vLLM 原生基准压测 |

## 2. 实验资产规模（复用优先）

- **24 个内置 Profile**（另加零压测探活 `env_probe`）：覆盖冒烟、A/B、冷热前缀与共享矩阵、长程编码与树形分支、投机解码、P/D 干扰、重尾回放、工具调用、TP 探针、Parity、5 维智能、Zipf、embedding/rerank、确定性 `conversation_replay`（支持 OTel GenAI JSONL trace）、深度推理 `reasoning_cot_asymmetric`、`kv_cache_eviction_thrash`、`rag_shared_knowledge_qa`、`poisson_burst_arrival`、`structured_json_constrained`、`soak` 与 24h 漂移监控 `soak_endurance`。
- **19 个原子实验（10 大类）+ 7 套场景配方 + 5 个 `init-spec` 预设**。完整明细与调优旋钮见 [references/profiles-atoms-recipes.md](references/profiles-atoms-recipes.md)。

```bash
# 查看目录与复用优先组合（--engine auto 优先外部引擎，缺失自动回退 httpx）
inferbench api atoms --category kv_cache
inferbench atoms show prefix_cold_warm_pair
inferbench api compose --recipe reasoning_model_eval --node-id <id> --model <m> --engine auto --preview-only
```

## 3. 规划前检查清单

1. **外部工具就绪度**：
   - `remote`：`inferbench toolchain status --require evalscope --require sglang_bench`（按需追加 `--require vllm_bench`）。
   - `local_agent`：`inferbench api nodes` 核对 `capabilities.external_runners` 与 `capabilities.external_runner_versions`。缺失或版本不匹配会在 `plan` 阶段 fail-closed 拦截。
2. **离线输入边界**：
   - 外部适配器默认离线合成/随机负载并设置 HF 离线环境变量。
   - 精确 token 计数用目标机本地目录 `extra_params.tokenizer_path`；EvalScope 本地数据集同时传 `extra_params.dataset` 与 `extra_params.dataset_path`。
   - 仅经人工明确批准后才允许 `allow_tokenizer_download=true` 或 `allow_dataset_download=true`。
   - 便携包限制：`sglang_bench` 便携包仅支持 `dataset_name=random-ids`；`evalscope` 便携包支持合成 prompt 与本地 tokenizer。
3. **高并发发压机检查**：
   - 确认发压机 `ulimit -n >= 65535`；高并发可设 `extra_params.worker_processes > 1` 启用多进程分片绕开 GIL（受限沙箱自动回退单进程）。
4. **隐私与落盘红线**：逐请求明细仅记录 `template_id`、`prompt_sha256`、`prompt_tokens` 与延迟指标，**严禁落盘 256K 原始 prompt 正文**（`FORBIDDEN_TRACE_BODY_KEYS`）。
