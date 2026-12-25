# 1222 · DeepSeek-V4-Flash 线上 AB 双路线实验总纲

> **版本**：`v2.1（引入 sglang-router DP-Aware 与智算平台 K8s 编排）` ｜ **生效日期**：2026-12-23
> **适用规格**：`deepseek-v4-flash`（FP8-w8a8，`ctx=262144`）｜ SGLang `0.5.18+dtk2604` ｜ `fp8_e4m3` KV ｜ 海光 BW1100（4 卡/实例；测试集群 2 台 × 8 卡 = 16 卡）
> **文档定位**：本文为 **1 主 + 3 子**实验体系的总纲，界定“总—分—总”实验逻辑、各实验臂的参数改动、对照目的与预期目标，以及终局收敛标准。具体启动命令、调优操作与 K8s 路由编排见配套子文档。

### 文档与工具索引

| 体系角色 | 文件链接 | 涵盖内容 |
| :--- | :--- | :--- |
| **子文档 1** | [TP-Only（纯 TP4）参数调优与对照实施手册](./1222-sub1-tp-only-tuning-runbook-2026-12-22.md) | `A0/A1/A2/A3` 及 Wave 2 逐臂参数、启动脚本、压测 SOP 与 `#33614` 应急预案 |
| **子文档 2** | [DP4+EP4 参数调优与对照实施手册](./1222-sub2-dp4ep4-tuning-runbook-2026-12-22.md) | 当前线上参数诊断、`Gate-0A/0B`、`Wave 0 (B_CUR)`、`B0–B3 / B_RTR_TUNE / DP-Prod` 及 1→2→4 Pod 逐级叠加手册 |
| **子文档 3** | [DP-Rank 前缀亲和与推理服务侧路由架构设计](./1222-dp-rank-affinity-service-side-plan-2026-12-22.md) | `sglang-router --dp-aware` 主线架构、智算平台 K8s（RBAC 受限）Headless DNS Sidecar 动态发现与健康检查、备选 `prefix_match_bounded` 与收敛手册 |
| **K8s 编排与 Sidecar** | [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml) · [dns_worker_sync.py](./specs/1222/sgl-router/dns_worker_sync.py) | Worker Headless Service + 三探针/`preStop` + `sglang-router (--dp-aware)` + Headless DNS 动态同步 Sidecar（免 RBAC） |
| **校验工具** | [gate0_and_preflight_1222.py](./specs/1222/gate0_and_preflight_1222.py) | `Gate-0A` 异 Rank 负对照、`Gate-0B` Router 联调探针、`/get_server_info` 全臂指纹断言（含 `B_CUR`）、`POST /flush_cache` 校验 |

### 执行路线图速览（要做几轮 / 每轮改什么 / 核心看什么）

> **一句话总览**：主攻 `DP4+EP4 + sglang-router` 路线共 **1 次探路 + 5 轮递进测试**（前 4 轮仅用 1 个 4 卡 Pod 将单实例调至最优，第 5 轮扩至 2 台 8 卡机 2–4 Pod 测集群弹性），最后与纯 `TP4`（路线一独立收敛的 `TP-Best`）做 **1 轮同台终局 PK** 拍板上线方案。

| 轮次 | 硬件规模 | 测试重点 | 唯一改动变量 | 核心关注指标与判据 |
| :--- | :---: | :--- | :--- | :--- |
| **探路 · `Gate-0A/0B`**（开跑前 10 分钟） | 1 Pod (4 卡) | 验证海光版 `0.5.18` 确实听从 `sglang-router --dp-aware` 的 Rank 定向 | 不改引擎参数，仅跑直连负对照与 Router 联调探针 | 过 Router 连发 2 次同长前缀第 2 次命中率 `≥ 50%`、无 `DPRoutingUnavailable`；**不通则直接切备选 `prefix_match_bounded`** |
| **第 1 轮 · `Wave 0`**（`B_CUR` vs `B_CUR+Router`） | 1 Pod (4 卡) | 保持当前线上原版脚本不动，单看“加个 Router”能救回多少命中率 | 引擎原参一字不改，**只改：是否前置 `sglang-router --dp-aware`** | 命中率能否从 `~74%–79%` 拉回 **`≥ 90%`**；同时量化“不修原参 `b=5`/`bs=16`/`mrr=100` 时延迟仍受限”的基线 |
| **第 2 轮 · `Wave 1`**（`B0_DIR` / `B0_RTR` / `B1`） | 1 Pod (4 卡) | 填平当前线上脚本 4 个大坑，校验 Router 损耗并测无投机底线 | 修齐 4 处参数（`b=3, mrr=32, bs=64, mem=0.85, fp8_e4m3`），对照直连理想亲和 vs Router vs 关投机 | Router 相对理想亲和的命中率/延迟偏差 **`≤ 3%`**、转发额外耗时 **`< 2 ms`**；对比 `B1` 定位投机偏斜占比 |
| **第 3 轮 · `Wave 2`**（`B2` → `B3`） | 1 Pod (4 卡) | 单变量压低长文热解码尾延迟至生产红线内 | 严格一次改一个：先改 `b=3→2`（`B2`），再改 `chunk=4096→2048/rank`（`B3`） | `B2` 4 卡接受率极差收敛至 **`≤ 0.4`**；`B3` 热 `TPOT P95 ≤ 50 ms`（绿 `≤ 45 ms`）；严守零乱码/零泄漏/零驱逐/HBM `≤ 92%` |
| **第 4 轮 · `Wave 2.5`**（`B_RTR_TUNE`） | 1 Pod (4 卡) | 专攻“全员共享 6K System Prompt 挤爆单卡”与“长文防冷启动乒乓” | 引擎定型，**只调 Router 3 个平衡阈值**（默认档 / 长文亲和档 / 共享打散档） | `S2d` 8 路共享 6K 前缀均匀打散 4 卡且命中 `≥ 85%`；`105K` 长文零乒乓冷 Prefill；短文并发不饿死 |
| **第 5 轮 · 阶段 3**（`DP-Prod` 多 Pod 叠加） | 2→4 Pod (8→16 卡) | 智算平台 K8s 免 RBAC 动态发现、跨机线性扩展与故障零中断 | Pod 数 `1→2→4`、Router `1→2` 副本（配网关粘性）、压测中人为扩缩/重启 Pod | 双 Pod 吞吐扩展 **`≥ 1.8×`**、全局命中 `≥ 85%`；Sidecar **`≤ 15s`** 自动纳管新 Pod；重启/缩容经 `preStop` 排空存量请求 **0 断连** |
| **终局 PK · Finals**（`DP-Prod` vs `TP-Best`） | 同机同窗 | 两条路线最优版背靠背全套复测，拍板终局上线架构 | 架构路线二选一（`DP4+EP4 + Router` vs `纯 TP4 + Router`） | 均须满足 `TPOT P95 ≤ 50 ms` 与质量零退化；对比低并发延迟 vs 高并发/KV 墙（`S2c`）吞吐是否领先 `≥ 30%`，胜出者独跑 30 分钟长稳 + `180K` 摸顶定版 |

---

## 第一部分【总】：实验逻辑、架构边界与统一标尺

### 1.1 双路线现状与“总—分—总”设计逻辑
线上两条部署路线具备互补的架构特性（基线数据见附录 A/B）：
- **路线一 · `TP-Only`（纯 `TP4`）**：单一共享 KV 池（`~4.06M tok`），无跨 Rank 锁步偏斜，稳态解码延迟低；当前瓶颈为 `105K C=8` 热 `TPOT P95 = 71.62 ms`（高于 `≤ 50 ms` 目标），同时单实例 KV 容量相对有限，在 `0.5.18` 上需防范 `#33614` 跨卡采样缺陷。
- **路线二 · `DP4+EP4`**：4 路独立 KV 池（`~13.51M tok`，**3.3× 容量**），天然免疫 `#33614`，长文冷 Prefill 耗时仅为纯 TP4 的一半以下（`23.7 s` vs `55.8 s`）。当前线上部署的命中率下降与延迟劣化，本质由两类独立根因叠加造成：
  1. **路由层**：DP 切分后前缀 KV 分散至 4 个 Rank 独立缓存，引擎默认 `--load-balance-method total_tokens` 不感知内容导致跨 Rank 缓存漂移；
  2. **引擎参数层**：当前线上脚本未显式指定 `--speculative-dspark-block-size`（隐式回落 `5`）、`max_running_requests=100` 叠加 `cuda_graph_max_bs=16`（触发 DeepEP 越界风险与并发 `>2` 退出 CUDA Graph）、`mem_fraction_static=0.80` 压缩 KV 容量。

为在公平、科学的口径下选出生产最优解，本方案采用**“总—分—总”**三段式推进，并依托现场 **2 台 8 卡 BW1100（共 16 卡）** 测试集群按“**单实例 4 卡对照 → 单机双实例 8 卡 → 跨机多实例 8–16 卡**”逐级验证：
1. **【总】统一标尺**：锁定公共不变量、AI 网关解耦边界与统一对称测试套件（涵盖 `S2c` KV 墙、`S2d` 共享 System Prompt 热点与 `S5` K8s 弹性扩缩演练）。
2. **【分】独立寻优**：路线一单变量收敛出 **`TP-Best`**；路线二通过 `Gate-0A/0B`、`Wave 0`（隔离验证纯加 `sglang-router --dp-aware` 收益）、`Wave 1/2`（引擎参数与 Router 阈值正交寻优）及多 Pod 叠加验证收敛出 **`DP-Prod`**。
3. **【总】同台收敛**：将 `TP-Best` 与 `DP-Prod` 置于同一台宿主机、同一时间窗内背靠背全套复测，按定量门禁完成终局选型、`S4` 长稳摸顶与证据仓入库。

```mermaid
flowchart TB
  subgraph T1["【总】统一前置与标尺（测试集群：2 台 × 8 卡 BW1100）"]
    U0["锁定公共不变量 · 同 4 卡独占串行 · assert-arm · /flush_cache<br/>统一测试套件 S1/S2a/S2b/S2c(KV墙)/S2d(共享Prompt)/S3/S5(K8s弹性)/Q1/T1"]
  end

  subgraph F1["【分 · 路线一】TP-Only 独立寻优（子文档 1）"]
    A1["Wave 1：A0(基线锚) / A1(chunk=4096) / A2(lpm) / A3(无投机质量锚)"]
    A2["Wave 2：按 A1/A2 落点条件探测 chunk=2048、b=3 或 mrr=24(bs=96)"]
    AB["产出：TP-Best"]
    A1 --> A2 --> AB
  end

  subgraph F2["【分 · 路线二】DP4+EP4 + sglang-router 独立寻优（子文档 2 & 3）"]
    B0G["Gate-0A/0B：Worker 线协议负对照 + sglang-router --dp-aware 联调"]
    BW0["Wave 0 (1 Pod 4卡)：B_CUR(线上原参) vs B_CUR+Router(纯加 Router 锚)"]
    B1["Wave 1 (1 Pod 4卡)：B0_DIR(理想亲和) vs B0_RTR(Router) / B1(无投机)"]
    B2["Wave 2 (1 Pod 4卡)：B2(b=2) → B3(chunk=2048/rank) → B_RTR_TUNE(阈值调优)"]
    BP["阶段 3 (多 Pod 叠加)：1 Pod → 单机 2 Pod(8卡) → 跨机 2~4 Pod(8~16卡)<br/>sglang-router(--dp-aware) + Headless DNS Sidecar → 产出 DP-Prod"]
    B0G --> BW0 --> B1 --> B2 --> BP
  end

  subgraph T2["【总】双最优同台对决与终局收敛"]
    PK["Finals：TP-Best vs DP-Prod 同机同窗背靠背全套复测"]
    S4["终胜臂独跑 S4 (30m Soak + 180K 摸顶) + S5 (K8s 弹性演练)"]
    DB["封存 InferBench rev2 → /tuning 台账采纳归档"]
    PK --> S4 --> DB
  end

  U0 --> A1
  U0 --> B0G
  AB --> PK
  BP --> PK
```

### 1.2 系统分层与职责边界（适配智算平台 K8s 受限 RBAC）
- **Agent Harness 层**：生成并透传跨轮稳定的 `X-Session-Id`，保持 System Prompt 前缀顺序一致，不感知底层并行拓扑。
- **AI 网关 / 智算平台入口层（引擎无关）**：承担 4 项标准职责——`/v1/*` 路径白名单、基于 `X-Session-Id` 的 Router 副本一致性哈希粘性（防多副本 Router 内存 Radix 树分裂）、原样透传 `X-Session-Id`、分上游基础观测；不感知 `dp_size`，不参与 Rank 级路由。
- **推理服务侧（K8s 编排）**：
  - **首选统一路由层**：独立 CPU Deployment 部署 **`sglang-router --policy cache_aware --dp-aware`**（`TP-Only` 多实例时不传 `--dp-aware`），配合同 Pod **Headless DNS Sidecar**（[dns_worker_sync.py](./specs/1222/sgl-router/dns_worker_sync.py)）轮询 Worker Headless Service DNS A 记录并调用 Router 动态管理 API，**无需 K8s RBAC** 即可自动发现 Ready Worker Pod IP 并按 `(Pod, DP-Rank)` 粒度调度。
  - **兜底备选**：仅当 `Gate-0B` 证实 `0.5.18+dtk2604` 与 `sglang-router --dp-aware` 存在协议不兼容，或 `B_RTR_TUNE` 无法消除共享大 System Prompt 热点时，切换子文档 3 方案 2（引擎内 `prefix_match_bounded`）闭环单 Pod 内 Rank 路由。

### 1.3 全局不变量与统一对称测试套件
- **公共不变量（除 `Wave 0` 复现当前线上脚本外，全臂锁定）**：`kv_cache_dtype=fp8_e4m3`、`page_size=256`、`mem_fraction_static=0.85`、`cuda_graph_max_bs_decode=64`（仅 `TP-Only` 探测 `mrr=24` 时同步放宽至 `96`）、`enable_mixed_chunk=False`、`chat_template=None`、`context_length=262144`、`dist_timeout=1800`、`watchdog_timeout=600`。
- **测量与隔离纪律**：性能套件统一开启 `ignore_eos=True` 锁定生成长度（`Q1` 保持 `False`）；每次切换实验臂均严格执行 `Recreate` 停机、30s 冷却、残留显存 `< 1%` 核验、`assert-arm` 指纹断言与 `flush-cache` 清空缓存（切换至 Router 链路时同步重建 Router Pod 清空近似前缀树）。本轮 `S2b` 采用 `20 轮 / max_tokens=128` 统一口径，与附录 A 历史口径（`30 轮 / max_tokens=256`）分列记录、不混比绝对值。

| 套件 | 场景定义 | 核心验证目标 |
| :--- | :--- | :--- |
| **S1** | 短文全并发 Goodput 扫频（`4K`, `C=1..32`；多 Pod 叠加按实例数同倍扩展并发） | 刻画低/高并发区间的 SLA 合规吞吐与延迟曲线 |
| **S2a** | 单路冷 Prefill（`64K`, `C=1`） | 剥离并发干扰，量化缩减 `chunked_prefill_size` 对冷 `TTFT` 的真实代价 |
| **S2b** | 长程编码热主场景（`64K→105K`, 单 Pod `C=8` / 双 Pod `C=16`, `20` 轮） | 线上主力负载，检验热 `TPOT/ITL P95 ≤ 50 ms`（绿 `≤ 45 ms`）与热命中率 `≥ 85%` |
| **S2c** | 长文高并发 KV 墙压力场（`32–48` 活跃 `64K–105K` 会话，`4.5M–6.0M tok` 工作集） | 跨越 `TP4` `4.06M tok` L1 KV 上限，量化 `DP4+EP4` `13.51M tok` 大 KV 池抗驱逐红利 |
| **S2d** | **共享长 System Prompt 热点场（新增）**：`8–16` 路独立会话共享相同 `6K` System Prompt + 各自多轮追加 | 专项验证 `sglang-router --policy cache_aware --dp-aware` 不会将全量新会话聚向单一 Rank，核验 4/8-Rank 均衡度与命中率 `≥ 85%` |
| **S3** | 超卖多前缀混合干扰（`C=24/32` 长短混合） | 激活等待队列，检验 `lpm` / Router 平衡阈值下的缓存复用增益与短请求防饿死（`TTFT P95` 恶化 `≤ 20%`） |
| **S4** | 长稳与极限摸顶（终胜臂独占：`30m Soak` + `180K`） | 验证长时间高负载运行无 `TTFT` 漂移、无 HBM 泄漏 |
| **S5** | **K8s 弹性扩缩与故障排空演练（新增）**：持续压测期间扩容 1 Pod、优雅缩容/重启 1 Pod | 验证 Headless DNS Sidecar 自动增删 Worker、`preStop` + `readinessProbe` 优雅排空（存量长请求零断连）、新 Pod 就绪后自动分摊流量 |
| **Q1** | 五维智力 + `Parity-Burst (C=8, 32 samples)` | 以 `A3` 为无投机质量金标准，拦截 `</think>` 泄漏、`U+FFFD`、截断与 `#33614` 并发采样异常 |
| **T1** | 全程资源遥测（`hy-smi` + RAM + `/dev/shm` + Worker/Router `/metrics`） | 持续监控 HBM 峰值（`≤ 92%`）、`num_retracted_reqs == 0`、4-Rank 接受率极差（`≤ 0.8`）、Router 转发额外延迟（`< 2 ms`） |

---

## 第二部分【分 · 路线一】：TP-Only（纯 TP4）实验设计

> **核心命题**：在保持单 KV 池低延迟与高命中优势的基础上，通过缩减 Prefill 分块与优化队列调度，将热解码尾延迟压入 `≤ 45 ms`，并确认零 `#33614` 质量与稳定性退化。
> **实施手册**：逐臂启动命令、环境变量与操作步骤见 [子文档 1](./1222-sub1-tp-only-tuning-runbook-2026-12-22.md)。

### 2.1 路线一逐臂参数改动、对照目的与预期目标

| 阶段 / 实验臂 | 主要修改参数（相对基线锚） | 对照对象与目的 | 预期目标 |
| :--- | :--- | :--- | :--- |
| **Wave 1 · `A0`** | 无改动（`b=2, chunk=8192, mrr=16, fcfs`） | 建立统一口径（`ignore_eos=True`）下的纯 `TP4` 基准锚 | 复现高命中率（`≥ 95%`）与低 `TPOT P50`（`~19 ms`），标定 `P95` 基线 |
| **Wave 1 · `A1`** | `--chunked-prefill-size`: **`8192 → 4096`** | vs `A0`：验证缩短单次 Prefill 分块对消除同批 Decode 插入阻塞的效果 | `S2b` 热 `TPOT/ITL P95` 降至 **`≤ 50 ms`（目标 `≤ 45 ms`）**，`S2a` 单路冷 `TTFT` 增幅 `< 10%` |
| **Wave 1 · `A2`** | `--schedule-policy`: **`fcfs → lpm`** | vs `A0`：验证超卖队列 `S3 (C=24 > mrr=16)` 下最长前缀优先调度的复用增益与公平性 | `S3` 长请求缓存命中率提升，且短请求 `TTFT P95` 较 `fcfs` **恶化 `≤ 20%`** |
| **Wave 1 · `A3`**（轻量） | 移除 `--speculative-*`（**`DSpark OFF`**） | vs `A0`：剥离投机解码，建立全实验的无投机智力与确定性金标准 | 产出 `LCB45` / `General60` / `Parity` 金标准，验证 `A0` 相对 `A3` 落后 `< 2` 题且无格式退化 |
| **Wave 2 · `TP-Best-chunk2048`**（条件） | 基于 `A1` (+`A2`)，下探 `--chunked-prefill-size`: **`4096 → 2048`** | 仅当 `A1` 热 `TPOT P95` 处于 `50–60 ms` 时触发，验证进一步缩块收益 | 将热 `TPOT P95` 压入 `≤ 50 ms` 安全线，同时确认冷 `TTFT` 代价可控 |
| **Wave 2 · `TP-Best-b3` / `mrr24`**（条件） | 探测 `b=2 → 3`（`mrr=16, bs=64`）；或 `mrr=16 → 24`（**同步放宽 `bs=64 → 96`**） | 仅当 `A1 ≤ 45 ms` 且 `A0` 无质量退化时触发，探索纯 `TP4` 更高吞吐与并发甜点 | 量化更高投机步长或并发上限的 Goodput 收益，确认 `Parity-Burst` 零 `#33614` 异常且 HBM `≤ 88%` |

路线一汇总全部正收益且通过 P0/P1 校验的最优配置，定型为 **`TP-Best`**，进入第四部分同台对决。

---

## 第三部分【分 · 路线二】：DP4+EP4 + `sglang-router` 实验设计

> **核心命题**：先在 **1 个 Worker Pod（4 卡，DP4+EP4）** 上严格单变量拆解“Router 恢复前缀命中率”与“引擎参数消除 `b=5`/Graph 回退/锁步阻塞”两层收益；再依托现场 **2 台 8 卡测试机（共 16 卡）** 逐级叠加至单机 2 Pod（8 卡）与跨机 2–4 Pod（8–16 卡），验证 **`sglang-router --policy cache_aware --dp-aware` + Headless DNS Sidecar** 在智算平台 K8s 下的端到端生产闭环。
> **实施手册**：当前线上参数诊断、9 项必留 DP+DeepEP 参数、逐臂脚本与叠加 SOP 见 [子文档 2](./1222-sub2-dp4ep4-tuning-runbook-2026-12-22.md)。

### 3.1 路线二逐臂参数改动、对照目的与预期目标

| 阶段 / 实验臂 | 规模 | 主要修改参数（相对上一阶） | 路由方式 | 对照对象与目的 | 预期目标 |
| :--- | :---: | :--- | :--- | :--- | :--- |
| **前置 · `Gate-0A/0B`** | 1 Pod (4 卡) | 不改引擎参数；先直连验证 `routed_dp_rank` / `x-data-parallel-rank`，再挂接 `sglang-router --policy cache_aware --dp-aware` | 直连负对照 + Router 联调 | 实证 `0.5.18+dtk2604` 接受外部 Rank 定向且 Router ↔ Worker 协议无错配 | `Gate-0A` 异 Rank 必 MISS / 同 Rank 必 HIT；`Gate-0B` 经 Router 两轮长前缀命中率 `≥ 50%` 且零 `DPRoutingUnavailable`（若 `Gate-0B` 失败则切方案 2 兜底） |
| **Wave 0 · `B_CUR`** | 1 Pod (4 卡) | **原样复现当前线上脚本**（隐式 `b=5, chunk=8192(2048/rank), mrr=100, bs=16, mem=0.80, total_tokens`） | 直连无亲和 | 建立当前内部测试的统一口径问题复现锚 | 复现跨 Rank 命中率下降（`~74%–79%`）与热 `TPOT P95` 劣化，作为基线参照 |
| **Wave 0 · `B_CUR+Router`** | 1 Pod (4 卡) | 引擎参数与 `B_CUR` **完全不动**，仅前置 `sglang-router` | `sglang-router --policy cache_aware --dp-aware` | vs `B_CUR`：**单变量剥离纯加 Router 的独立收益**，同时实证“不改 `b=5`/Graph 回退为何延迟仍不达标” | 命中率拉升至 `≥ 90%`，量化冷 Prefill 削减量；同时确认热 `TPOT P95` 仍受 `b=5`/`bs=16` 压制，为 Wave 1 改参提供直接依据 |
| **Wave 1 · `B0_DIR`** | 1 Pod (4 卡) | 修正原版 4 处缺陷：`b=3, chunk=16384(4096/rank), mrr=32, bs=64, mem=0.85, fp8_e4m3`，保留 9 项 DP+DeepEP 与全部 36 项算子变量 | 压测直连均匀 `2-2-2-2` 亲和 | vs `B_CUR+Router`：剥离 `b=5`/Graph 回退/DeepEP 越界；同时标定单实例理想亲和上限 | 热命中率 `≥ 95%`，热 `TPOT P95` 较 `B_CUR+Router` 大幅下降，标定 `b=3` 理想基线 |
| **Wave 1 · `B0_RTR`** | 1 Pod (4 卡) | 引擎参数与 `B0_DIR` 完全一致 | `sglang-router --policy cache_aware --dp-aware` | vs `B0_DIR`：量化 `sglang-router` 近似 Radix 树相对理想静态亲和的真实折损与转发开销 | `S2b` 命中率与热 `TPOT P95` 相对 `B0_DIR` 偏差 **`≤ 3%`**，Router 额外延迟 **`< 2 ms`** |
| **Wave 1 · `B1`** | 1 Pod (4 卡) | 相对 `B0_DIR` 移除 `--speculative-*`（**`DSpark OFF`**） | 压测直连均匀亲和 | vs `B0_DIR`：剥离 DSpark 4-Rank 接受率偏斜引发的 EP 锁步拖尾 | 测出无投机纯 `DP4+EP4` 解码延迟底线，定位热解码延迟核心成因 |
| **Wave 2 · `B2`**（单变量） | 1 Pod (4 卡) | 相对 `B0_RTR` 仅改 `--speculative-dspark-block-size`: **`3 → 2`**（`mrr=32, chunk=4096/rank`） | `sglang-router --dp-aware`（配直连抽检） | vs `B0_RTR`：量化降低投机步长对收窄 4-Rank 接受率极差与降低验证开销的收益 | 4-Rank 接受率极差收敛至 **`≤ 0.4`（绿区）**，热 `TPOT P50/P95` 较 `B0_RTR` 显著下降 |
| **Wave 2 · `B3`**（单变量） | 1 Pod (4 卡) | 相对 `B2` 仅改 `--chunked-prefill-size`: **`16384 → 8192`**（实效 **`4096 → 2048/rank`**） | `sglang-router --dp-aware` | vs `B2`：量化腰斩单次 Prefill 分块对缓解跨 Rank 锁步阻塞的收益 | 热 `TPOT P95` 压降至 **`≤ 50 ms`（目标 `≤ 45 ms`）**，且 `S2a` 冷 `TTFT` 代价可控 |
| **Wave 2.5 · `B_RTR_TUNE`** | 1 Pod (4 卡) | 锁定 `B2/B3` 胜出引擎参数（按 `A2` 结果复核 `lpm`） | 调优 `--cache-threshold`、`--balance-abs-threshold`、`--balance-rel-threshold` | 专攻 `S2d` 共享 6K System Prompt 热点与 `S2b`/`S3` 长短混合溢出平衡 | ① `S2d` 4-Rank 请求分布均衡、无单 Rank 积压；② `105K` 长文零乒乓冷 Prefill；③ 短文过载平滑溢出且 `num_retracted_reqs == 0` |
| **阶段 3 · `DP-Prod`**（多 Pod 叠加） | 1 → 2 → 4 Pod（4 → 8 → 16 卡） | 锁定 `DP-Best` 引擎与 Router 阈值，按单机双 NUMA（8 卡）→ 跨 2 机（8–16 卡）逐级扩容 | `sglang-router (--dp-aware)` + **Headless DNS Sidecar**（免 RBAC） | 验收智算平台 K8s 下跨 Pod + 跨 Rank 全局缓存路由与 `S5` 弹性扩缩/排空 | ① 双 Pod 吞吐线性扩展 `≥ 1.8×`，跨 Pod 命中率 `≥ 85%`；② `S5` 扩缩容/重启期间存量长请求零中断、新 Pod 自动纳管 |

路线二通过单 Pod 与多 Pod 闭环验收的最优配置，定型为 **`DP-Prod`**，进入第四部分同台对决。

---

## 第四部分【总】：双最优同台对决与终局收敛

### 4.1 同台背靠背复测规程（`TP-Best` vs `DP-Prod`）
两条路线分别定型后，在同一台 4 卡宿主机（及单机 8 卡双 Pod 同规模对比）、同一时间窗内连续背靠背执行完整对称复测（`S1 / S2a / S2b / S2c / S2d / S3 / Q1 / T1`），杜绝跨天或异机数据拼凑。对决中 `DP-Prod` 以真实生产态（经 `sglang-router --dp-aware` + Headless DNS Sidecar）迎战 `TP-Best`（多实例时同经 `sglang-router --policy cache_aware`）：

| 对比维度 | 核心指标 | `TP-Best`（纯 TP4） | `DP-Prod`（`DP4+EP4 + Router`） | 裁决参考 |
| :--- | :--- | :--- | :--- | :--- |
| **短文吞吐 (`S1`)** | `C=1..16` / `C=24..32` SLA Goodput | 待同台填报 | 待同台填报 | 低并发看 `C ≤ 16`，高并发看 `C=24–32` 优势是否 `≥ 30%` |
| **冷启动 (`S2a`)** | `64K C=1` 单路冷 `TTFT P50` | 待同台填报 | 待同台填报 | 越低越优 |
| **长程热解码 (`S2b`)** | `105K C=8` 热 `TPOT P50/P95` / 命中率 | 待同台填报 | 待同台填报 | 均须满足 `P95 ≤ 50 ms`（绿 `≤ 45 ms`）、命中率 `≥ 85%` |
| **长文 KV 墙 (`S2c`)** | `4.5M–6.0M tok` 工作集驱逐率 / 命中率 / `TPOT P95` | 待同台填报 | 待同台填报 | 量化 `DP4+EP4` `13.51M tok` 大 KV 池抗驱逐红利 |
| **共享前缀热点 (`S2d`)** | `6K` 共享 System Prompt 均衡度 / 命中率 | 待同台填报 | 待同台填报 | 确认无单 Rank 热点积压、命中率 `≥ 85%` |
| **混合公平性 (`S3`)** | `C=24/32` 长请求命中率 / 短请求 `TTFT P95` | 待同台填报 | 待同台填报 | 无短请求饿死、无 `num_retracted_reqs` |
| **质量与一致性 (`Q1`)** | `LCB45` vs `A3` / `Parity-Burst C=8` / 泄漏 | 待同台填报 | 待同台填报 | 零 `</think>` 泄漏、零 `U+FFFD`、零 `#33614` 异常 |
| **资源与路由 (`T1`)** | HBM 峰值 / 4-Rank 极差 / Router 额外开销 | 待同台填报 | 待同台填报 | HBM `≤ 92%`（绿 `≤ 88%`）、极差 `≤ 0.8`、路由延迟 `< 2 ms` |

### 4.2 P0 淘汰红线与终局收敛决策矩阵
**P0 淘汰红线（命中任一项即淘汰）**：
1. `</think>` 泄漏、`U+FFFD` 或空 `content > 0`；
2. `num_retracted_reqs > 0` 或非偶发请求错误率 `> 0.5%`；
3. `hy-smi` HBM 峰值 `> 92%`；
4. DP 4-Rank `avg_spec_accept_length` 极差 `> 0.8`；
5. `LCB45` 落后 `A3` 达 `≥ 2` 题（触发逐题 Diff 人工复核）。

| 同台对决结论 | 线上终局收敛动作 |
| :--- | :--- |
| **`TP-Best` 胜出**<br/>（`TP-Best` 达标且 `C ≤ 16` 全面领先；`DP-Prod` 热解码未达 `≤ 50 ms`，或在 `S1 (C=24–32)` / `S2c` 优势 `< 30%`） | **全量收敛至 `TP-Best`**：单机 8 卡双 NUMA 部署 `2 × TP-Best`，跨 2 机部署 `4 × TP-Best`，前置 `sglang-router (--policy cache_aware)` + Headless DNS Sidecar |
| **`DP-Prod` 胜出**<br/>（`DP-Prod` 热 `TPOT P95 ≤ 50 ms`，且在 `S1 (C=24–32)` 或 `S2c` KV 墙领先 `≥ 30%`，或在 `C ≤ 16` 持平且兼具大 KV 池与冷 Prefill 优势） | **以 `DP-Prod`（`sglang-router --dp-aware` + Headless DNS Sidecar）为主力扩量**：全量淘汰原版 `b=5 / mrr=100 / bs=16 / 裸 total_tokens` 配置 |
| **双路线互补**<br/>（`TP-Best` 在 `C ≤ 16` 延迟明显更优，且 `DP-Prod` 在 `C=24–32` / `S2c` 吞吐领先 `≥ 30%` 且均满足 `≤ 50 ms`） | **保留双池分流**：智算平台按独立 `routing-pool` 标签分别挂载各自 `sglang-router` 池，AI 网关按业务 SLA 分流（低并发极速走 `TP-Best`，高并发/海量长会话走 `DP-Prod`） |

### 4.3 终胜臂 `S4`/`S5` 验收与证据仓归档
终胜臂独占执行 **`S4`（`soak_1800s_c8` + `coding_180k C=1, 4`）** 与多 Pod **`S5`（K8s 弹性扩缩 + 优雅排空演练）** → 回传结果入库 **`InferBench` 证据仓**，封存不可变修订 **`EXP-2026W52-1221AB:rev2`**（`supersedes_summary_sha256` 指向 `rev1` 摘要 `0749cb31...`）→ 通过 `tuning-evidence-publication/v2` 刷新 PostgreSQL `/tuning` 台账并执行 `adopt_experiment` 完成闭环。

---

## 附录 A：已核验三臂实测基线（历史参考）

> 原版 `REF-NODE`（`DP4+EP4 + b=5`）即当前待优化脚本对应形态；本表历史长文口径为 `30 轮 / max_tokens=256`，仅作背景参考。

| 场景 | 指标 | **A 版本（纯 TP4）** | **B 版本（DP4+EP4，无亲和）** | **已退役原版（当前脚本对应基线）** |
| :--- | :--- | :--- | :--- | :--- |
| 短文 `4K C=16` | `tps` / `TPOT P50` / 命中率 | `416.2` / `29.3 ms` / `98.5%` | `275.5` / `45.9 ms` / `74.0%` | `189.6` / `75.5 ms` / `26.9%` |
| 长文 `105K C=8` | 冷 `TTFT P50` | `55.8 s` | `23.7 s` | `22.0 s` |
| 长文 `105K C=8` | 热 `TPOT P50 / P95` | `18.95 / 71.62 ms` | `71.91 / 462.39 ms` | `111.70 / 882.75 ms` |
| 长文 `105K C=8` | 热前缀命中率 | `97.9%` | `90.1%` | `78.8%` |
| `General60`（`v2.1`） | 得分 / `E2E P95` | `48/60 (80.0%)` / `3.44 s` | `48/60 (80.0%)` / `4.81 s` | `47/60 (78.3%)` / `5.05 s` |
| 4-Rank 接受率极差 | `spec_accept_length` 极差 | 单 Rank 无极差（`2.9`） | `0.44`（黄） | `1.275–1.975`（红） |
| `num_retracted_reqs` / 泄漏 | 稳定性与内容安全 | `0` / `0` | `0` / `0` | `0` / `0` |

## 附录 B：缓存命中与延迟根因拆解（HIT vs MISS）

| 场景 / 组别 | **HIT（命中缓存）** | **MISS（未命中缓存）** | 诊断结论 |
| :--- | :--- | :--- | :--- |
| 已退役原版 · `105K C=8` | `n=80`｜`TPOT 116.3 / 882.8 ms` | `n=16`｜`TPOT 363.3 / 800.5 ms` | 命中缓存后热解码仍严重塌陷，证明仅上 Router 不修正 `b=5`/`bs=16` 无法达标 |
| B 版本（无亲和）· `105K C=8` | `n=224`｜`TPOT 65.2 / 427.5 ms` | `n=16`｜`TPOT 23.4 / 322.2 ms` | 命中后仍慢于 A 稳态 3–6×，需逐层剥离 `b=3` 与分块锁步根因 |
| A 版本 · `105K C=8` | `n=236`｜`TPOT 19.3 / 64.3 ms` | `n=4`｜`TPOT 279.9 / 598.6 ms` | 单 KV 池稳态显著最优 |
