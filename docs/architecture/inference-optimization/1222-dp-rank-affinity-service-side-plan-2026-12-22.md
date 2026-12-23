# 1222 子文档 3 · DP-Rank 前缀亲和与推理服务侧路由架构设计

> **版本**：`v2.0（正式发版）` ｜ **生效日期**：2026-12-22
> **适用规格**：`deepseek-v4-flash`（FP8-w8a8，`ctx=262144`）｜ SGLang `0.5.18+dtk2604` ｜ 海光 BW1100（4 卡/实例）
> **关联文档**：[1222 实验总纲（主文档）](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) ｜ [子文档 1 · TP-Only 手册](./1222-sub1-tp-only-tuning-runbook-2026-12-22.md) ｜ [子文档 2 · DP4+EP4 手册](./1222-sub2-dp4ep4-tuning-runbook-2026-12-22.md)
> **文档定位**：本文定义推理服务侧前缀亲和与集群路由的目标架构、核心算法伪代码、部署编排与终局收敛切换手册。具体源码与 K8s 清单存放于 `specs/1222/` 独立目录。

---

## 一、系统分层架构与 AI 网关职责边界

### 1.1 目标分层拓扑

```mermaid
flowchart LR
  subgraph APP["Agent Harness / 客户端"]
    U["标准 OpenAI /v1/* 请求<br/>透传稳定 X-Session-Id"]
  end

  subgraph GW["AI 网关层（引擎无关 · 零耦合）"]
    G1["1. 路径白名单：仅放行 /v1/*<br/>2. 实例级会话黏性：锁定目标上游 Pod<br/>3. 原样透传 X-Session-Id<br/>4. 分上游基础观测"]
  end

  subgraph SVCA["推理服务 A（纯 TP4 · 单 KV 池）"]
    A1["SGLang :8000 (dp=1)<br/>多实例扩容前置 sgl-router"]
  end

  subgraph SVCB["推理服务 B（DP4+EP4 · 引擎内亲和）"]
    B1["SGLang :8000<br/>DataParallelController 内置 prefix_match_bounded<br/>会话键优先 + 固定前缀窗口单调兜底 + 按长度分级溢出<br/>4 路独立 KV 缓存池（Rank 0/1/2/3）"]
  end

  U --> G1
  G1 -->|"A 上游"| A1
  G1 -->|"B 上游（标准 /v1/*）"| B1
```

### 1.2 AI 网关层标准契约（零引擎耦合）
AI 网关层保持与推理引擎内部并行拓扑完全解耦——不感知 `dp_size`，不参与 Rank 级路由与重试，仅承担以下 4 项通用能力：
1. **安全白名单**：对外仅放行 `/v1/*`，屏蔽 `/metrics`、`/get_server_info`、`/flush_cache`、`/hicache/*`。
2. **实例级会话黏性**：按 `X-Session-Id` 将同一会话全程锁定至同一上游实例，避免跨实例或跨 A/B 漂移。
3. **请求头原样透传**：完整透传 `X-Session-Id` 至上游，不改写请求体。
4. **分上游观测**：按 `upstream=A / B` 独立采集请求量、错误率、超时、`TTFT`、`TPOT` 及 `usage.prompt_tokens_details.cached_tokens`。

---

## 二、推理服务侧三套架构方案选型矩阵

| 架构方案 | 落地周期 | 引擎侵入度 | 负载感知与防热点机制 | 适用场景 | 独立实现文件 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **方案 1：引擎内 `prefix_match_bounded`** | **3–5 天** | 轻度（2 个 Python 文件） | 会话键优先打散大 System Prompt + 固定前缀窗口单调兜底 + 按长度分级溢出 | **DP4+EP4 生产主力**：零额外网络跳数，引擎原生完成 DP-Rank 亲和 | [prefix_match_bounded.py](./specs/1222/sglang-prefix-match/prefix_match_bounded.py) · [Dockerfile](./specs/1222/sglang-prefix-match/Dockerfile) |
| **方案 2：集群级 `sgl-router`** | 1–2 周 | 零侵入（独立 Rust 路由层） | 近似 Radix 前缀树 + ZMQ KV-Events + 熔断保护 | **多副本集群扩容**：如单机 8 卡双 `TP-Best` 实例统一调度 | [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml) |
| **方案 3：全量收敛至 `TP-Best`** | 1 天切换 | 零（单 KV 池架构） | 单一共享 KV 池，天然无跨 Rank 路由复杂度 | **纯 TP4 胜出终局**：同台对决确认 `TP-Best` 全面领先时执行 | [1221A 部署方案](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) + 方案 2 清单 |

---

## 三、方案 1：SGLang 引擎内 `prefix_match_bounded`

> **实现文件**：[prefix_match_bounded.py](./specs/1222/sglang-prefix-match/prefix_match_bounded.py) ｜ [Dockerfile](./specs/1222/sglang-prefix-match/Dockerfile)

将 DP-Rank 亲和调度直接内化至 SGLang `DataParallelController`，零额外网络跳数且对 AI 网关与客户端完全透明。算法采用**两级亲和键 + 按长度分级溢出**机制，解决两类典型生产痛点：
1. **规避大 System Prompt 全量碰撞与多轮漂移**：当所有客户端共享 `5K–10K tokens` 的统一 System Prompt 时，优先对网关透传的 `X-Session-Id`（`routing_key`）做哈希，将不同会话均匀打散至 4 个 Rank；无会话键时回退至严格前缀单调的固定前缀窗口 `input_ids[:aligned(min(len, 2048))]`，保证多轮对话追加内容时 `primary_rank` 100% 恒定。
2. **规避长文冷 Prefill 抖动**：`105K` 长文切换 Rank 的冷 Prefill 代价高达 `~20 s`，远高于单 Rank 排队延迟（`~40 ms`）。因此短请求（`< 8K`）在主 Rank 过载时积极溢出均衡，长请求（`≥ 8K`）实行强亲和保护，仅在主 Rank 触及 `per_rank_mrr` 硬上限时才溢出。

### 3.1 源码集成点（纯 Python，不重编 DTK C++ 算子）
- `python/sglang/srt/server_args.py`：在 `--load-balance-method` 可选值中注册 `"prefix_match_bounded"`。
- `python/sglang/srt/managers/data_parallel_controller.py`：注册枚举与分发入口 `dispatching_prefix_match_bounded`，并确保 OpenAI Serving 层将 `X-Session-Id` / `x-smg-routing-key` 透传至 `req.routing_key`。

### 3.2 核心调度伪代码

```text
CONFIG:
  PREFIX_WINDOW_TOKENS = 2048, PAGE_ALIGN = 256
  LONG_PROMPT_TOKENS = 8192
  SHORT_OVERFLOW_RATIO = 1.5, SHORT_OVERFLOW_MIN_REQS = 4, SHORT_OVERFLOW_DELTA = 2
  PER_RANK_MRR = max_running_requests / dp_size  // 如 32 / 4 = 8

DISPATCH(req):
  // 1. 显式 routed_dp_rank 最高优先级（兼容定向压测）
  if req.data_parallel_rank in [0, dp_size):
      return send_to_worker(req.data_parallel_rank, req)

  // 2. 两级亲和键计算主 Rank
  routing_key = req.routing_key ?? req.session_id
  if routing_key:
      primary_rank = blake2b_u64(routing_key) % dp_size
  elif not empty(req.input_ids):
      // 无会话键兜底：固定前缀窗口 input_ids[:aligned(min(len, 2048))]，多轮增长永不漂移
      primary_rank = blake2b_u64(fixed_prefix_window(req.input_ids)) % dp_size
  else:
      return round_robin_dispatch(req)

  // 3. 按 Prompt 长度分级有界溢出
  loads = get_current_rank_loads()  // [running_reqs_0 .. running_reqs_3]
  min_load = min(loads)
  primary_load = loads[primary_rank]

  if len(req.input_ids) >= LONG_PROMPT_TOKENS:
      // 长文强亲和保护：仅主 Rank 触及单 Rank 硬上限且存在轻载 Rank 时溢出
      overflow = (primary_load >= PER_RANK_MRR and min_load < primary_load)
  else:
      // 短文积极均衡：防单 Rank 瞬时热点
      threshold = max(min_load * SHORT_OVERFLOW_RATIO, min_load + SHORT_OVERFLOW_DELTA)
      overflow = (primary_load >= SHORT_OVERFLOW_MIN_REQS and primary_load > threshold)

  target_rank = argmin(loads) if overflow else primary_rank
  return send_to_worker(target_rank, req)
```

### 3.3 发布、验证与回退标准
- **发布**：基于 [Dockerfile](./specs/1222/sglang-prefix-match/Dockerfile) 构建 2 层衍生镜像，启动参数设为 `--load-balance-method prefix_match_bounded`（完整保留其余 8 项 DP+DeepEP 参数）。
- **四项验收门禁**：
  1. **防大 System Prompt 碰撞**：8 个不同 `X-Session-Id` 携带相同 `6K` System Prompt，分布覆盖全部 4 个 Rank。
  2. **跨轮亲和与前缀单调性**：同一 `X-Session-Id` 连发 20 轮均命中同一 Rank（命中率 `≥ 90%`）；无会话键时 Prompt 长度从 `2500 → 3500 → 5000 → 10000` 递增，`primary_rank` 100% 恒定。
  3. **按长度分级溢出**：短文（`2K`）8 路同键并发在第 5 路起自动溢出；长文（`105K`）在 `primary_load=5, min_load=2` 时坚持主 Rank，仅触及 `PER_RANK_MRR` 时溢出且 `num_retracted_reqs == 0`。
  4. **全量回归**：通过 `assert-arm --arm B_PROD --base-arm <DP-Best>` 及 `Q1 / S2b / S2c / S3` 回归测试。
- **回退**：将 `--load-balance-method` 切回 `total_tokens` 重建 Pod。

---

## 四、方案 2：集群级 `sgl-router`（多副本平台化）

> **实现文件**：[k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml)

多副本扩容阶段（例如单台 8 卡 BW1100 部署 2 个 `TP-Best` 实例），在 AI 网关与推理 Worker 池之间部署 Rust 编写的 **`sgl-router`**，统一承接集群级缓存感知路由。

### 4.1 路由策略与双池适配边界

```text
ROUTE_POLICY (cache_aware):
  matched_worker, match_ratio = radix_tree.longest_prefix_match(req.prompt)
  min_load = min(worker.running_reqs for worker in healthy_workers)

  if match_ratio >= CACHE_THRESHOLD (0.5)
     and matched_worker.running_reqs <= max(min_load * BALANCE_REL (1.5), min_load + BALANCE_ABS (4)):
      return forward(matched_worker, req)

  return forward(argmin_load(healthy_workers), req)
```

- **A 池（纯 TP4 多实例）**：开箱即用。各实例均为独立单 KV 池（`dp=1`），`sgl-router` 通过 K8s `--service-discovery` 自动发现健康 Pod 并维护全局前缀树。
- **B 池（DP-Attention 多实例）**：`0.5.18` 下由 `sgl-router` 负责跨实例调度，单实例内部 4-Rank 亲和由方案 1 闭环；后续升级至支持 Rank-multiplexed KV-Events 的引擎版本后实现全栈统一调度。

### 4.2 高可用部署与灰度切流
- **高可用配置**：2 副本反亲和部署，`--request-timeout-secs 3600` 覆盖 `180K–256K` 长程生成，`:29000` 暴露 Prometheus 指标（详见 [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml)）。
- **灰度切流步骤**：部署并确认 `/readiness == 200` → AI 网关配置新上游指向 `sgl-router` Service → 按 `10% → 50% → 100%` 灰度观测跨实例命中率（`≥ 85%`）与路由开销（`< 2 ms`）→ 异常时网关一键切回直连单 Pod Service。

---

## 五、方案 3：全量收敛至 `TP-Best`（纯 TP4 终局）

当同台背靠背对决确认 **`TP-Best`** 全面胜出时，下线 B 实例并将释放的 4 张 BW1100 扩容为第 2 个 `TP-Best` 实例，从架构层面彻底消除 DP-Rank 路由复杂度。

### 5.1 定量收敛门禁（全部满足即触发收敛）

```text
CONVERGE_TO_TP_BEST IF:
  P0_PASS(TP_Best):
      think_leak == 0 AND ufffd == 0 AND empty_content == 0
      AND num_retracted_reqs == 0 AND hbm_peak <= 92% (green <= 88%)
      AND (A3.lcb45 - TP_Best.lcb45) < 2
      AND parity_burst_c8_32samples == PASS (zero #33614 glitch)
  AND P1_PASS(TP_Best):
      S2b_hot_TPOT_P95 <= 50ms (green <= 45ms) AND hot_hit_rate >= 85%
      AND (if lpm: S3_short_TTFT_P95_delta <= +20%)
  AND DOMINANCE:
      TP_Best.goodput(C<=16) > DP_Prod.goodput(C<=16)
      AND NOT (DP_Prod.hot_TPOT_P95 <= 50ms
               AND (DP_Prod.goodput(C=24..32) >= 1.3 * TP_Best.goodput
                    OR DP_Prod.S2c_KV_wall_advantage >= 30%))
```

### 5.2 五步平滑切换 Runbook
- **目标配置**：在 [1221A 部署方案](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) 基础上合入 Wave 1/2 胜出参数（如 `--chunked-prefill-size 4096`、`schedule_policy`、`mrr=16, bs=64`；若启用 `mrr=24` 同步设置 `bs=96`），常备无 DSpark 回退 YAML 应对 `#33614`，待 `sglang:0.5.23-dtk26041-hcu` 交付后升级根治。
- **切换步骤**：
  1. **摘流 B 上游**：AI 网关将 B 权重置 `0`，等待 60s 排空并观测 `TP-Best` 稳态运行 15 分钟。
  2. **归档并下线 `1221B`**：备份 YAML 后 `scale --replicas=0`，核验 `hy-smi` 4 卡残留显存 `< 1%`。
  3. **扩容双 NUMA `TP-Best`**：按 NUMA 0（卡 `0–3`）与 NUMA 1（卡 `4–7`，避开故障卡）拉起第 2 个 `TP-Best` 实例，完成 `/get_server_info` + 双探针 + `Parity-Burst` 验收。
  4. **前置 `sgl-router`（方案 2）**：将双 `TP-Best` 实例接入 `sgl-router --policy cache_aware`，形成 8 卡 `8.12M tokens` 共享路由池。
  5. **证据仓与台账归档**：封存 `InferBench` 不可变修订 `EXP-2026W52-1221AB:rev2`（`supersedes_summary_sha256` 指向 `rev1`），刷新 `/tuning` 台账并执行 `adopt_experiment`。
