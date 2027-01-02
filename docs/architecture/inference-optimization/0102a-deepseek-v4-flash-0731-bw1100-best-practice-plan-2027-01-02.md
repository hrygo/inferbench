# 海光 BW1100（8×144.0 GiB）部署 DeepSeek-V4-Flash (0731) 最佳投产方案与理论性能目标

> **版本**：`v2.3-standalone` ｜ **核验日期**：2027-01-02 ｜ **所属体系**：[0102 · DeepSeek-V4 与 V4.1-Flash 代际对比总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) ｜ **姊妹方案**：[0102b · DeepSeek-V4.1-Flash (1214) 独立方案](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)
> **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ` 芯片代号，整机 `1,152.0 GiB` HBM3，单卡 `354 TFLOPS` BF16 / `~850 TOPS` FP8·INT8，带宽 `2.4 TB/s`，双 NUMA Socket × 4 卡，机内 `HSW` 片间交换矩阵 `8×8 1-hop` 专用全互联；现网物理机 `256C / ~1.5 TiB RAM`）
> **目标模型**：**`DeepSeek-V4-Flash (0731)`**（`hygon/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8`，`284.0B` 总参 / `13.0B` 对称激活，`43` 层 `E=256` 路由专家激活 `Top-6` + `1` 共享专家，`CSA+HCA+mHC` + 同源 `DSpark`，纯文本高确定性代码与长仓问答主力）
> **统一口径**：容量严格遵守 `1024` 二进制口径（`KiB / MiB / GiB`）；性能目标严格区分 **实测锚点**、**显式闭式纯解码稳态（`Steady-State`）** 与 **纯 HBM3 带宽物理上界（`Roofline UB`）**。术语与压测代号（`S2b`/`S2c`/`S2d`/`r90`）详见 [0102 §六](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md)。

---

## 执行摘要：`DeepSeek-V4-Flash (0731)` 三套分级拓扑总裁决

| 决策维度 | **方案 A1：`1221A`（`2 × 纯 TP4` 低延迟交互池）** | **方案 A2：`1221B`（`2 × DP4+EP4` 现网高容量主力池）** | **方案 A3（理论极限轨道）：`1 × DP8+EP8` @ `DTK 26.10`** |
| :--- | :--- | :--- | :--- |
| **最佳适用场景** | 单流与中低并发（`C ≤ 16`）IDE 实时补全、低延迟交互式代码生成 | `DTK 26.04.1` 存量集群多租户长上下文（`64K–256K`）防 KV 驱逐 | 已升级 `rock-6.4.2-V2.1.0` + `DTK 26.10` 节点的整机吞吐与超长上下文天花板 |
| **引擎与底座栈** | `sglang-das 0.5.18+dtk2604`（现网压测闭环；[1221A 基线](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md)） | `sglang-das 0.5.18+dtk2604`（现网压测闭环；[1221B 基线](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md)） | `DTK 26.10` + `vLLM 0.28.1/0.33.0-dtk2610`（原生 DP 协调器直出）或待交付 `sglang-das 0.5.23+` |
| **部署粒度与 NUMA** | 单机 2 个 4 卡实例，分别绑定 `NUMA 0 (卡 0–3)` 与 `NUMA 1 (卡 4–7)` | 单机 2 个 4 卡实例，分别绑定 `NUMA 0` 与 `NUMA 1`（`attn_tp=1`） | 单机 1 个 8 卡全互联实例，依托 `HSW 8×8 1-hop` 矩阵消除 2 份重复路由专家 |
| **单卡物理权重占用** | `66.12 GiB/卡`（整机存 2 份共 `528.99 GiB`） | `71.00 GiB/卡`（`64.50` 路由 + `6.50` `attn_tp=1` 非路由复制） | **`38.75 GiB/卡`**（`258.00/8 + 6.50`，较 A1 净省 **`219.0 GiB`** / 较 A2 净省 **`258.0 GiB`** 整机 HBM3） |
| **整机有效净 KV 池** | `8.12M tokens`（两份镜像池，每 4 卡 `4.06M`） | **`27.01M tokens`**（8 个独立 Rank，`3.33×` A1） | **`~57.0M tokens`**（8 个独立 Rank，**`2.11×` A2 / `7.02×` A1**） |
| **核心调度与投机参数** | `ctx=262144, kv=fp8_e4m3, mem=0.85, chunk=4096, mrr=16/inst, bs=64, DSPARK b=2` | `ctx=262144, kv=fp8_e4m3, mem=0.85, chunk=8192 (2048/rank), mrr=32/inst, bs=64, DSPARK b=2`（吞吐可寻优 `b=3`，切档须重启） | `ctx=262144, kv=fp8_e4m3, block_size=256, util=0.85, DP8+EP8, seqs=16/rank, batched=2048/rank, DSPARK b=2` |
| **前置路由与安全边界** | 离线加固 `sglang-router --policy cache_aware`（无 `--dp-aware`）；同机 Worker 绑 `127.0.0.1` | 离线加固 `sglang-router --policy cache_aware --dp-aware --cache-threshold 0.55`；同机 Worker 绑 `127.0.0.1` | `vLLM` 路线走原生 DP API 入口（**不挂 `sglang-router --dp-aware`**，无前缀亲和的原生 `vLLM DP8` 仅适用冷启与纯吞吐基线）；`85%` 热前缀命中目标以 `sglang-das 0.5.23+ + sglang-router --dp-aware`（或具备 DP 前缀亲和路由的 `vllm-plugin-das`）为前提 |
| **单流 / 满载稳态目标** | `C=1`: **`61.3 tok/s (16.3 ms)`** [实测 `tpot 15.8–16.1 ms` / E2E `56.24–56.78`]；`C=32`: `924.9 tok/s` [单 4 卡代码 `401–433` 线性 `×2` 推算 E2E `~800–832`] | `C=1`: `49.3 tok/s (20.3 ms)` [实测 `tpot 21.1–21.7 ms`]；`C=64`: **`1,274.9 tok/s (50.2 ms)`** [E2E `~980–1,100`] | `C=1`: `57.1 tok/s (17.5 ms)`；`C=64`: **`1,616.2 tok/s (39.6 ms)`** [E2E `~1,260–1,420`] |

---

## 一、 底层张量几何解剖与 `EXP-2026W51 / W52` 实机压测复盘

### 1.1 `DeepSeek-V4-Flash (0731)` 精确模型几何

- **骨干结构**：`43` 层（`hidden_size = 4096, moe_intermediate_size = 2048`），采用 `CSA + HCA + mHC` 注意力与残差框架并内置同源 `DSpark` 投机草稿头，原生支持 `1,048,576`（1M）上下文（生产锁定 `--context-length 262144`）。
- **精确路由专家与参数拆分**：每层 **`E = 256` 路由专家激活 `Top-6`**（单专家单 Token 命中概率 $p = 6/256 = 2.34375\%$）+ `1` 共享专家：
  - 路由 MoE 参数 `277.03B` = **`258.00 GiB`**（Channel-FP8 W8A8）；
  - 共享专家参数 `1.08B` = **`1.01 GiB`**（FP8）；
  - 注意力投影 + 词嵌入 + `LM Head` + 同源 `DSpark` 草稿头 `~5.89B` = **`5.49 GiB`**（其中纯文本解码活跃读取约 `~4.49 GiB`，不含冷词表行 `~1.00 GiB`，加共享专家后解码活跃非路由权重合计 `~5.50 GiB`）；
  - 合计总参 **`284.0B`**（唯一 GPU 权重 **`264.50 GiB`** = `258.00 GiB` 路由 + `6.50 GiB` 非路由），预填充与解码对称激活 **`13.0B`**（稀疏比 `4.6%`）。
- **MLA Latent KV 与运行时物理开销**：主干全层 `fp8_e4m3` MLA Latent 约 `~3,560 B/tok`（`3.477 KiB/tok`）；在海光 `sglang-das` 实际运行态中，叠加稀疏 Indexer、同源 `DSpark` 草稿状态与分页元数据后，集群实测每 Token 综合 HBM 占用精确收敛于 **`8.98 ~ 9.03 KiB/tok/Rank`**（`1221A`: `34.78 GiB → 4,059,136 tok`；`1221B`: `29.08 GiB/Rank → 3,376,640 tok/Rank`）。
- **能力基线**：AA 智能 `26.2`（IRT `308`）、`SWE-Verified 79.0%`、`GPQA Diamond 90.8%`、历史 `EXP-2026W52-1221AB` `General60` 档案记录 `80.0%`（`48/60`）、**无幻觉率 `64.0%`**。

### 1.2 退役原版脚本三大病灶与 `EXP-2026W51 / W52` 压测实证

1. **隐式 `b=5` 触发 DeepEP 越界**：未显式传 `--speculative-dspark-block-size` 时回落默认值 `5`（验证步每请求占 `6` 槽位），叠加 `max_running_requests=100`（单 Rank `25` 路）触发 `25 × 6 = 150 > 128`（`SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK`）低延迟解码缓冲越界，且 4-Rank 投机接受率极差恶化至 `1.275–1.975`。
2. **静态图桶失配导致 Eager 灾难性回退**：旧配置 `cuda_graph_max_bs=16` 在 `(5+1) × C_rank > 16`（单 Rank 并发 `> 2`）时全量退出 HIP Graph 回退慢速 Eager——单 4 卡实测 `128K C=4` 跌至 **`4.17 tok/s`**（`TPOT P95 = 1,212.7 ms`）；修正为 `1221A (b=2, bs=64, chunk=8192)` 后同场景单 4 卡跃升至 **`85.89 tok/s`（`+1,959%`）**，`105K C=8` 热解码 `TPOT P95` 从 `882.75 ms` 骤降至 **`71.62 ms`**（纯 `HIT` 组 `64.3 ms`；本方案进一步将 `A1` 收紧至 `chunk=4096`，目标把 `S2b` 热 `TPOT P95` 压入 `≤ 50.0 ms` 红线），单 4 卡 `4K C=16` 实测达 **`416.2 tok/s`**（较 [1222 附录 A](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) 退役原版 `189.6 tok/s` 提升 **`+119.5%`**）。
3. **无亲和 DP 轮询、标签泄漏与 `sgl-project/sglang#33614` 跨卡缺陷**：
   - 裸 DP 轮询令 `4K` 前缀缓存命中率跌至 `26.9%–74.0%`，前置 `sglang-router --policy cache_aware --dp-aware` 后拉回 `≥ 90%`；
   - 历史 `EXP-2026W51-011` 智力评分器（旧版 `v2.1`，现仓库内置演进为 `IntelSandboxScorer v2.4`，见 `inferbench/adapters/analysis/intel_scorer.py`）曾在未锁解析器的候选臂检出 `45` 处 `</think>` 泄漏，确立 `--reasoning-parser deepseek-v4` 硬门禁；
   - `A2 (DP4+EP4)` 因 `attn_tp = 1` **天然免疫 `0.5.18` 纯 `TP4` 偶发的跨卡采样 `U+FFFD`/挂死缺陷（`sgl-project/sglang#33614`）**。

---

## 二、 并行拓扑推演与 `A1 → A2 → A3` 演进边界

```mermaid
flowchart LR
    GW["AI 网关 (/v1/* · X-Session-Id 一致性哈希粘性)"]
    RTR["离线加固 sglang-router (1 Active + 1 Standby)<br/>--policy cache_aware [--dp-aware] --cache-threshold 0.55<br/>--model-path LOCAL + HF_HUB_OFFLINE=1"]

    subgraph NODE_2604["DTK 26.04.1 存量节点：双半机 NUMA 严格隔离 (2×4卡)"]
      S0["NUMA Socket 0 · 卡 0–3 (127.0.0.1:8001)<br/>A1: 纯 TP4 (4.06M KV) 或 A2: DP4+EP4 (13.51M KV)"]
      S1["NUMA Socket 1 · 卡 4–7 (127.0.0.1:8002)<br/>A1: 纯 TP4 (4.06M KV) 或 A2: DP4+EP4 (13.51M KV)"]
    end

    subgraph NODE_2610["DTK 26.10 升级节点：整机 8 卡 HSW 1-hop 合池 (1×8卡)"]
      FULL_VLLM["方案 A3 (vLLM 原生 DP 入口 :8000)<br/>单卡权重 38.75 GiB · ~57.0M KV · C=64 稳态 1,616 tok/s"]
      FULL_SGL["方案 A3 (sglang-das 0.5.23+ :8001)<br/>接入 sglang-router --dp-aware"]
    end

    GW --> RTR
    GW -- "vLLM 原生 DP8 直出" --> FULL_VLLM
    RTR -- "现网双半机池" --> S0
    RTR -- "现网双半机池" --> S1
    RTR -- "sglang 0.5.23+ 8卡池" --> FULL_SGL
```

**三套拓扑精准切换条件**：
1. **选 A1（`2 × 纯 TP4`）**：并发较低（整机 `C ≤ 16`）、单半机活跃工作集 `< 3.4M tokens`（`85%` 安全线），极致追求单流 `16.3 ms` TPOT 体感；
2. **切 A2（`2 × DP4+EP4`）**：单半机活跃 KV 逼近 `4.0M tokens`、高频新建 `105K` 长上下文会话（单 4 卡 `105K C=8` 冷 `TTFT P50` 从 `55.8 s` 骤降至 **`23.7 s`，快 `2.35×`**），或作为 A1 遭遇 `sgl-project/sglang#33614` 时的秒级切流容灾池；
3. **升 A3（`1 × DP8+EP8` @ `DTK 26.10`）**：节点完成宿主机 `rock-6.4.2-V2.1.0` 升级并通过 `S0Auditor`（`driver_audit.dtk2610_ready == True`）后，消除整机两份重复 `258.00 GiB` 路由权重，将有效 KV 翻倍至 **`~57.0M tokens`**，同时借 `DTK 26.10` `W8A8 GEMM +20%` 与单卡路由权重砍半把 `C=64` 稳态吞吐拉升至 **`1,616.2 tok/s`**。

---

## 三、 `1024` 二进制显存精确账本与 `32K–256K` 驻留上限

### 3.1 `attn_tp=1` 非路由权重复制核算与单卡 `144.0 GiB` 全科目账本

在 `DP+EP`（`attn_tp = 1`）下，`258.00 GiB` 路由专家按 `EP` 切分，而 `6.50 GiB` 非路由权重在每张卡完整复制 `1` 份：
- **A1（`2 × 纯 TP4`）**：$264.50 / 4 = 66.12\text{ GiB/卡}$；
- **A2（`2 × DP4+EP4`）**：$258.00 / 4 + 6.50 = 71.00\text{ GiB/卡}$（较 A1 多出 `4.88 GiB` 非路由复制 + `~0.82 GiB` DeepEP 静态缓冲，精确解释 `1221B` 实测净 KV `29.08 GiB` 较 `1221A` `34.78 GiB` 少 **`5.70 GiB/卡`** 的物理差值）；
- **A3（`1 × DP8+EP8`）**：$258.00 / 8 + 6.50 = 38.75\text{ GiB/卡}$（单卡净释放 `32.25 GiB` 给 KV 池）。

| 资源科目（二进制 `1 GiB = 1024^3 B`） | 方案 **A1**：`2 × 纯 TP4` (`mem=0.85`) | 方案 **A2**：`2 × (DP4+EP4)` (`mem=0.85`) | 方案 **A3**：`1 × (DP8+EP8)` (`mem=0.85`) |
| :--- | ---: | ---: | ---: |
| **单卡物理 HBM3 总量** | `144.00 GiB` | `144.00 GiB` | `144.00 GiB` |
| **静态分配预算 (`mem_fraction_static`)** | `122.40 GiB` | `122.40 GiB` | `122.40 GiB` |
| **其中：单卡物理驻留权重** | `66.12 GiB`（整机 `528.99 GiB`） | `71.00 GiB`（整机 `568.00 GiB`） | **`38.75 GiB`**（整机 `310.00 GiB`） |
| **其中：静态图 (`bs=64`) + DeepEP + 激活工作区** | `21.50 GiB` | `22.32 GiB` | `22.55 GiB` |
| **其中：单卡净可用 KV Cache 池** | **`34.78 GiB`**（实测精确值） | **`29.08 GiB`**（实测精确值） | **`~61.10 GiB`** |
| **整机有效独立 KV 显存 / 总 Token 池** | `69.56 GiB`（2 镜像池） / **`8.12M`** | `232.64 GiB`（8 独立池） / **`27.01M`** | **`~488.80 GiB`**（8 独立池） / **`~57.0M`** |
| **非静态保留区（RCCL / 碎片余量）** | `21.60 GiB` | `21.60 GiB` | `21.60 GiB` |
| **最低物理 RAM / K8s Pod 配额 / `/dev/shm`** | `≥ 256 GiB`(单4卡) / `256Gi` / `32 GiB` | `≥ 256 GiB`(单4卡) / `256Gi` / `32 GiB` | `≥ 512 GiB` / `512Gi` / `64 GiB` |

> 现网 BW1100 节点实测物理内存 `~1.5 TiB`（`1,506.4 GiB`），双半机同机部署（`replicas: 2 × 256Gi = 512Gi`）绰绰有余；若在 `256 GiB` 最低门槛物理机运行，单机仅部署 1 个 4 卡实例（`replicas: 1`）。

### 3.2 各上下文阶梯 `85%` KV 池温驻留会话上限（按实测 `8.98 ~ 9.03 KiB/tok/Rank`）

| 等效会话上下文长度 | **A1 (`2 × 纯 TP4`)** 整机温驻留上限 | **A2 (`2 × DP4+EP4`)** 整机温驻留上限 | **A3 (`1 × DP8+EP8`)** 整机温驻留上限 |
| :--- | ---: | ---: | ---: |
| **`32K`（常规代码生成 / 补全）** | `210 路`（活跃并发受 `mrr=16×2` 门控） | `700 路`（`mrr=32×2`） | **`~1,478 路`** |
| **`64K`（多文件仓库重构）** | `105 路` | `350 路` | **`~739 路`** |
| **`128K`（长程代码库问答）** | `52 路` | `175 路` | **`~369 路`** |
| **`256K`（`262,144` 满窗全仓走查）** | `26 路`（易触发 LRU 驱逐） | `87 路`（跨过 `S2c` KV 墙） | **`~184 路`** |

---

## 四、 第一性原理闭式三层 Roofline 方程与理论性能目标

### 4.1 `E=256, Top-6` 精确专家访存与显式闭式周期方程

单卡峰值带宽 $B_{\text{HBM3,card}} = 2.4\text{ TB/s} = 2,235.17\text{ GiB/s}$（有效带宽效率 $\eta_{\text{BW}} \approx 0.72 \Rightarrow B_{\text{eff}} = 1,609.33\text{ GiB/s}$），FP8/INT8 算力 `850 TOPS/卡`。对单实例内总验证 Token 数 $M = C_{\text{inst}} \cdot (b + 1)$（`A1/A2` 在 `C ≥ 2` 时 $C_{\text{inst}} = C / 2$、`C = 1` 时 $C_{\text{inst}} = 1$；`A3` 为整机共享 $C_{\text{inst}} = C$），单步从单张卡 HBM3 读取的去重路由专家字节数为：

$$W_{\text{routed,card}}(M) = \frac{258.00\text{ GiB}}{E_{\text{ep}}} \cdot \left[1 - \left(1 - \frac{6}{256}\right)^{M}\right]$$

解码活跃非路由读取为 $W_{\text{non-routed,dec}} = 5.50 / \text{attn\_tp}\text{ GiB}$（排除 `~1.00 GiB` 冷词表行：`A1` 单卡 `1.38 GiB`，`A2/A3` 单卡 `5.50 GiB`）。完整投机周期耗时为：

$$T_{\text{cycle}}(M) = \underbrace{\frac{1000 \cdot \left[W_{\text{non-routed,dec}} + W_{\text{routed,card}}(M) + B_{\text{KV,card}}(C, L)\right]}{1,609.33\text{ GiB/s}}}_{T_{\text{bw}}(M)} + T_{\text{draft}}(b) + T_{\text{tile+sync}}(M)$$

$$B_{\text{KV,card}}(C, L) = \frac{C_{\text{inst}}}{N_{\text{card,inst}}} \cdot \frac{L \cdot 3,560}{1024^{3}}\text{ GiB},\quad \text{TPOT} = \frac{T_{\text{cycle}}(M)}{\alpha},\quad \text{TPS} = \frac{1000 \cdot C}{\text{TPOT}},\quad \text{UB} = \frac{1000 \cdot C \cdot \alpha}{T_{\text{bw}}(M)}$$

其中 $N_{\text{card,inst}} = 4$（`A1` `TP4` 四卡切分 KV、`A2` `DP4` 每 Rank 承载 $C_{\text{inst}}/4$ 路序列）或 $8$（`A3` `DP8` 每 Rank 承载 $C/8$ 路序列），$T_{\text{cycle}}, T_{\text{bw}}, \text{TPOT}$ 单位均为 `ms`（下表 `TPS` 按 `TPOT` 保留 `0.1 ms` 后代入 `1000·C/TPOT` 闭合）；$3,560\text{ B/tok}$（`105K` 取 $L=107,520$）为全层 MLA Latent 扫描保守上界，实际 `CSA` 稀疏 `index_topk` 会进一步抑制超长窗 KV 访存膨胀。

**显式标定参数（对齐 `EXP-2026W52-1221AB` `ws132a`（单 4 卡 `1221A` 纯 TP4 实测臂）与 `ws131b`（单 4 卡 `1221B` DP4+EP4 实测臂）实测，无隐藏黑盒项）**：
- **纯带宽物理上界（`Roofline UB`）**：仅保留 $T_{\text{bw}}(M)$（令 $T_{\text{draft}} = T_{\text{tile+sync}} = 0$），在 `C=1` 下单卡读字节为 `A1: 5.81 GiB < A3: 7.73 GiB < A2: 9.94 GiB`，因此物理带宽上界严格满足 **`A1 (734) > A3 (552) > A2 (429)`**；
- **草稿步与同步/核发射标定**（`b=2`）：`A1` 取 $T_{\text{draft}} = 16.5\text{ ms}, T_{\text{tile+sync}} = 22.0 + 0.38M\text{ ms}$；`A2` 取 $T_{\text{draft}} = 18.5\text{ ms}, T_{\text{tile+sync}} = 28.0 + 0.36M\text{ ms}$；`A3 (@ DTK 26.10)` 受益于 `W8A8 GEMM +20%` 与 COV5 核优化取 $T_{\text{draft}} = 17.0\text{ ms}, T_{\text{tile+sync}} = 24.0 + 0.16M\text{ ms}$；
- **平均接受长度 $\alpha$（`b=2` 理论上限 `3.0`）**：通用业务并发阶梯取 $\alpha = 2.65\,(C=1..2) / 2.55\,(C=16) / 2.45\,(C=32) / 2.40\,(C=64)$（注：高可预测结构化代码回放 `1221A` 实测可达 $\alpha \approx 2.9$，见 [1222 附录 A](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md)）。在 `C=64` 专家饱和区，**A3 单卡物理权重读取 `38.75 GiB` 较 A2（`71.00 GiB`）纯权重访存直降 `-45.4%`**。

### 4.2 Prefill 首字延迟（`TTFT`）与 Decode（`C=1..64`）理论性能目标全表

| 工况类别（整机 `8 × 144.0 GiB`） | **A1 (`2 × 纯 TP4`, `b=2`)** | **A2 (`2 × DP4+EP4`, `b=2`)** | **A3 (`1 × DP8+EP8 @ DTK 26.10`, `b=2`)** | `EXP-2026W52` 实测锚点与工程结论 |
| :--- | :--- | :--- | :--- | :--- |
| **Prefill `4K C=1` 冷（端到端 / 算力下界）｜`85%` 热** | **实测 `0.24 s`**（下界 `0.08 s`）｜`0.05 s` | **实测 `0.29 s`**（下界 `0.09 s`）｜`0.05 s` | 目标 `0.22–0.26 s`（下界 `0.08 s`）｜`0.05 s` | `warehouse.db` 实测 `ws132a 239–246 ms`、`ws131b 285–288 ms`（含调度与分词开销） |
| **Prefill `64K C=1` 冷 / `85%` 热** | `3.05 s` / `0.49 s` | `3.20–3.80 s` / `0.52 s` | `2.80–3.30 s` / `0.45 s` | 离线 Router 热命中后压至 `0.5 s` 级 |
| **Prefill `105K` 并发冷启**（每 4 卡 `C=8`） | 单 4 卡实测 `P50 = 55.8 s` | **单 4 卡实测 `P50 = 23.7 s`**（快 `2.35×`） | 理论 `19.5–22.0 s` | `DP-Attn` 彻底消除多并发注意力串行排队 |
| **Prefill `256K C=1` 冷 / `85%` 热** | `35.36 s` / `5.34 s` | `28.0–34.0 s` / `4.80 s` | `24.0–29.0 s` / `4.20 s` | 长程多轮依赖高前缀命中率避开冷算 |
| **Decode `4K C=1`**（`UB` / 稳态） | `UB 734` ｜ **`61.3 / 16.3 ms`** | `UB 429` ｜ `49.3 / 20.3 ms` | `UB 552` ｜ `57.1 / 17.5 ms` | `ws132a` 实测纯解码 `tpot 15.8–16.1 ms`（E2E `wall_tps 56.24–56.78`）；`ws131b` 实测 `tpot 21.1–21.7 ms`（E2E `42.6–43.8`） |
| **Decode `4K C=2`**（每半机 `C=1`） | `UB 1,469` ｜ **`122.7 / 16.3 ms`** | `UB 858` ｜ `98.5 / 20.3 ms` | `UB 871` ｜ `110.5 / 18.1 ms` | 双半机物理隔离，线性 `2.0×` 叠加 |
| **Decode `4K C=16`**（每半机 `C=8`） | `UB 2,234` ｜ **`620.2 / 25.8 ms`**（E2E `~474`） | `UB 1,959` ｜ `536.9 / 29.8 ms`（加路由 E2E `~430–470`） | `UB 2,392` ｜ **`620.2 / 25.8 ms`** | 单 4 卡实测：`ws132a` `tpot 27.4–29.3 ms / wall 234–237`；无路由 `ws131b` `tpot 31.6–34.2 ms / wall 185–214`（加 Router 收敛至稳态） |
| **Decode `4K C=32`**（每半机 `C=16`） | `UB 2,787` ｜ `924.9 / 34.6 ms`（单 4 卡代码 `401–433` 线性 `×2` 推算 E2E `~800–832`） | `UB 2,554` ｜ `829.0 / 38.6 ms`（加路由+`b=2` E2E `~660–740`） | `UB 3,658` ｜ **`1,006.3 / 31.8 ms`** | 单 4 卡实测：`ws132a` 代码 `α≈2.85` 达 `tpot 29.3–29.6 ms / wall 401–433`；无路由 `b=3` `ws131b` 为 `43.8–50.7 ms / 254–299` |
| **Decode `4K C=64`**（每半机 `C=32`） | 超默认 `mrr=16×2` 上限 | `UB 3,893` ｜ **`1,274.9 / 50.2 ms`**（E2E `~980–1,100`） | `UB 6,588` ｜ **`1,616.2 / 39.6 ms`**（E2E `~1,260–1,420`） | A3 单卡达 **`202.0 tok/s/卡`**（纯解码稳态天花板） |
| **Decode `105K` 热解码 `C=16`** | `615.4 / 26.0 ms`（`1221A chunk=8192` 实测 `P50 18.95 / P95 71.62 ms`，`HIT 64.3 ms`） | `533.3 / 30.0 ms`（`chunk=2048/rank` 压 `P95 ≤ 45 ms`） | `617.8 / 25.9 ms` | `A1` 缩至 `chunk=4096` 压 `S2b P95 ≤ 50 ms`；`128K C=4` 单 4 卡 `1221A` 实测 `85.89 tok/s (23.5 ms)` |

> **A3 热命中前提说明**：上表中 **A3** 的 `85%` 热前缀命中目标（`64K 0.45 s`、`256K 4.20 s` 与 `105K` 热解码）以 **`sglang-das 0.5.23+ + sglang-router --dp-aware`**（或经海光实证具备跨 Rank 前缀亲和路由的 `vllm-plugin-das` 版本）为前提；现阶段无跨 Rank 前缀亲和的原生 `vLLM DP8` 直出仅用于冷启与纯吞吐基线评估，热命中生产流量须待前缀路由补齐后再切入。

---

## 五、 生产可直接投产容器、Worker、离线 Router 与 K8s `StatefulSet` 清单

### 5.1 宿主机非特权加固容器拉起脚本（`/dev/mkfd` + 禁 `/opt/dtk` + 三引擎 NVMe JIT 缓存）

```bash
#!/usr/bin/env bash
# 文件名: docker_run_dsv4_0731_bw1100.sh
# 注: --trust-remote-code 执行模型目录内自定义代码，离线摆渡入网前须先校验权重目录 SHA256SUMS 并以只读 (:ro) 挂载。
# 注: A3 (DTK 26.10 vLLM) 路线替换镜像为 WORKER_IMAGE=<internal-registry>/hygon/vllm:0.33.0-ubuntu22.04-dtk2610-py3.12 (或 0.28.1)。
# 注: 裸机同容器双半机并跑时，Worker 脚本已默认按端口隔离 JIT 缓存子目录 (/root/.cache/{deep_gemm,triton}/p${PORT})，建议首次冷编译仍串行预热。
# 容器内后台启动示例（PID 1 为 sleep infinity，exec -d 须重定向输出至挂载的 /var/log/sglang 持久日志）:
#   docker exec -d -e NUMA_NODE=0 -e GPU_IDS=0,1,2,3 -e PORT=8001 dsv4-0731-worker \
#     bash -lc 'exec /workspace/start_dsv4_0731_dp4ep4_1221b.sh >/var/log/sglang/dsv4_worker_8001.log 2>&1'
set -euo pipefail

export MODEL_DIR="${MODEL_DIR:-/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8}"
export JIT_CACHE_DIR="${JIT_CACHE_DIR:-/data/cache/dsv4_jit_cache}"
export SCRIPTS_DIR="${SCRIPTS_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)}"
export LOG_DIR="${LOG_DIR:-/var/log/sglang}"
export WORKER_IMAGE="${WORKER_IMAGE:-<internal-registry>/hygon/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10}"

[[ "$WORKER_IMAGE" != *"<internal-registry>"* ]] || { echo "[FATAL] 请设置真实的 WORKER_IMAGE 地址" >&2; exit 1; }
test -d "$MODEL_DIR"   || { echo "[FATAL] MODEL_DIR 不存在: $MODEL_DIR" >&2; exit 1; }
test -d "$SCRIPTS_DIR" || { echo "[FATAL] SCRIPTS_DIR 不存在: $SCRIPTS_DIR" >&2; exit 1; }
test -c /dev/kfd       || { echo "[FATAL] /dev/kfd 缺失" >&2; exit 1; }

if [[ -f "${MODEL_DIR}/SHA256SUMS" ]]; then
  (cd "$MODEL_DIR" && sha256sum -c SHA256SUMS)
else
  echo "[WARN] 未检测到 ${MODEL_DIR}/SHA256SUMS，--trust-remote-code 入网前建议落盘哈希清单" >&2
fi

if [[ -f "${MODEL_DIR}/model.safetensors.index.json" ]]; then
  python3 - "$MODEL_DIR" << 'PY'
import json, os, sys
d = sys.argv[1]
with open(os.path.join(d, "model.safetensors.index.json"), encoding="utf-8") as fh:
    idx = json.load(fh)
files = sorted(set(idx["weight_map"].values()))
missing = [f for f in files if not os.path.isfile(os.path.join(d, f))]
assert not missing, f"权重分片缺失 ({len(missing)}): {missing[:5]}"
print(f"[PREFLIGHT PASS] shards={len(files)} complete")
PY
fi

mkdir -p "${JIT_CACHE_DIR}/deepgemm" "${JIT_CACHE_DIR}/triton" "${JIT_CACHE_DIR}/vllm" "${LOG_DIR}"

DEV_ARGS=(--device=/dev/kfd --device=/dev/dri)
if [[ -c /dev/mkfd ]]; then
  DEV_ARGS+=(--device=/dev/mkfd)
else
  echo "[WARN] 宿主机缺少 /dev/mkfd，容器内 hy-smi 遥测将不可用" >&2
fi

EXTRA_MOUNTS=()
[[ -d /usr/local/hyhal ]] && EXTRA_MOUNTS+=(-v /usr/local/hyhal:/usr/local/hyhal:ro)
[[ -d /opt/hyhal ]]       && EXTRA_MOUNTS+=(-v /opt/hyhal:/opt/hyhal:ro)

# 严禁挂载宿主机 /opt/dtk（防旧版库遮蔽容器内 DTK 引发 ABI 崩溃），严禁使用 --privileged
docker run -d --name dsv4-0731-worker \
  "${DEV_ARGS[@]}" \
  --group-add video \
  --cap-add=SYS_PTRACE --cap-add=SYS_NICE --cap-add=IPC_LOCK \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1:-1 \
  --ipc=host --network=host \
  "${EXTRA_MOUNTS[@]}" \
  -v "${SCRIPTS_DIR}:/workspace:ro" \
  -v "${LOG_DIR}:/var/log/sglang" \
  -v "${JIT_CACHE_DIR}/deepgemm:/root/.cache/deep_gemm" \
  -v "${JIT_CACHE_DIR}/triton:/root/.triton/cache" \
  -v "${JIT_CACHE_DIR}/vllm:/root/.cache/vllm" \
  -v "${MODEL_DIR}:/models/dsv4:ro" \
  "$WORKER_IMAGE" sleep infinity
```

### 5.2 方案 A1 / A2 / A3 启动脚本（显式对齐 `topologies.json` 平台模板配置）

> **环境变量核验说明**：原始平台台账 `topologies.json` 记录的是智算平台 Pod 级显式注入模板（含 `PORT` 计 `1221A` 18 项、`1221B` 43 项）：`1221A` 继承基础镜像 `sglang:0.5.18-ubuntu22.04-dtk26041-py3.10` `ENV` 中的非 EP 通用算子默认值，仅在 Pod 层显式导出 `17` 项通信/`DSpark`/禁 EP 变量 + `PORT`；`1221B` 显式钉死 `42` 项全量算子与 DeepEP 变量 + `PORT`（其中 `ROCSHMEM_*` 3 项为两套模板共同依赖的平台注入项）。下方脚本已完整对齐并追加按端口隔离的 JIT 缓存路径，裸 Docker 与独立 K8s 下均可零缺失运行；且仅在显式传入 `GPU_IDS` 时覆写 `HIP_VISIBLE_DEVICES`（K8s 下自动沿用设备插件分配结果）。

#### （1）方案 A1：`start_dsv4_0731_tp4_1221a.sh`（显式对齐 `1221A` 17 项导出变量 + `PORT`，支持 `DSPARK_ENABLED=0` 逃生回退）

```bash
#!/usr/bin/env bash
# 文件名: start_dsv4_0731_tp4_1221a.sh
# 裸机整机双实例 (首次冷编译建议先等实例 1 就绪再起实例 2):
#   NUMA_NODE=0 GPU_IDS=0,1,2,3 PORT=8001 bash -lc ./start_dsv4_0731_tp4_1221a.sh
#   NUMA_NODE=1 GPU_IDS=4,5,6,7 PORT=8002 bash -lc ./start_dsv4_0731_tp4_1221a.sh
set -euo pipefail

if [[ -f /etc/profile.d/vendor.sh ]]; then
  set +eu
  source /etc/profile.d/vendor.sh
  set -eu
fi
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY DCU_VISIBLE_DEVICES

# 仅在裸机显式传 GPU_IDS 时覆写，避免在 K8s 下覆盖设备插件分配的卡号
if [[ -n "${GPU_IDS:-}" ]]; then
  export HIP_VISIBLE_DEVICES="${GPU_IDS}"
  export CUDA_VISIBLE_DEVICES="${GPU_IDS}"
fi

MODEL_PATH="${MODEL_PATH:-/models/dsv4}"
WORKER_HOST="${WORKER_HOST:-127.0.0.1}"          # 同机前置 Router 默认绑 127.0.0.1 隔离管理面；K8s 跨 Pod 设为 0.0.0.0 并配 NetworkPolicy
PORT="${PORT:-8001}"
CHUNKED_PREFILL="${CHUNKED_PREFILL:-4096}"
MAX_RUNNING="${MAX_RUNNING:-16}"
CUDA_GRAPH_MAX_BS="${CUDA_GRAPH_MAX_BS:-64}"
DSPARK_ENABLED="${DSPARK_ENABLED:-1}"
DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"

# 完整显式导出 1221A 17 项平台模板变量（与 PORT 合计 18 项）+ 按端口隔离双 JIT 缓存路径
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export ROCSHMEM_DISABLE_HDP_FLUSH=1
export ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288
export ROCSHMEM_HEAP_SIZE=3173741824
export NCCL_IB_DISABLE=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1
export DG_JIT_CACHE_DIR="${DG_JIT_CACHE_DIR:-/root/.cache/deep_gemm/p${PORT}}"
export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-/root/.triton/cache/p${PORT}}"
mkdir -p "$DG_JIT_CACHE_DIR" "$TRITON_CACHE_DIR"

# DSpark 静态验证必需项（仅在 DSPARK_ENABLED=0 回滚时按 1221a §7.2 一并清理）
export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1

# 清理纯 TP4 无关的 EP 算子与 DeepEP 上限
export SGLANG_USE_LIGHTOP_EP_GATHER=0
export SGLANG_USE_LIGHTOP_EP_MOE_ALIGN=0
export SGLANG_USE_LIGHTOP_EP_SCATTER=0
unset SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK || true

test -d "$MODEL_PATH" || { echo "[FATAL] MODEL_PATH 不存在: $MODEL_PATH" >&2; exit 1; }

SPEC_ARGS=()
SPEC_MULT=1
if [[ "$DSPARK_ENABLED" == "1" ]]; then
  [[ "$DSPARK_BLOCK_SIZE" -ne 5 ]] || { echo "[FATAL] 严禁使用 DSPARK_BLOCK_SIZE=5" >&2; exit 1; }
  SPEC_MULT=$(( DSPARK_BLOCK_SIZE + 1 ))
  SPEC_ARGS=(
    --speculative-algorithm DSPARK --speculative-draft-model-path "$MODEL_PATH"
    --speculative-dspark-block-size "$DSPARK_BLOCK_SIZE"
  )
else
  unset SGLANG_RAGGED_VERIFY_MODE SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS \
        SGLANG_DSPARK_ENABLE_MULTI_STREAM SGLANG_DSPARK_FAST_KERNEL \
        SGLANG_DSPARK_FAST_SAMPLING SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD || true
fi

VERIFY_SLOTS=$(( MAX_RUNNING * SPEC_MULT ))
[[ "$VERIFY_SLOTS" -le "$CUDA_GRAPH_MAX_BS" ]] || {
  echo "[FATAL] 静态图槽位越界: ${VERIFY_SLOTS} > CUDA_GRAPH_MAX_BS (${CUDA_GRAPH_MAX_BS})" >&2; exit 1
}

NUMA_PREFIX=()
if [[ -n "${NUMA_NODE:-}" ]]; then
  if command -v numactl >/dev/null 2>&1 && numactl --cpunodebind="$NUMA_NODE" --membind="$NUMA_NODE" true 2>/dev/null; then
    NUMA_PREFIX=(numactl "--cpunodebind=${NUMA_NODE}" "--membind=${NUMA_NODE}")
  else
    echo "[WARN] NUMA_NODE=${NUMA_NODE} 已指定但 numactl 不可用或受限，跳过进程级 NUMA 绑定" >&2
  fi
fi

EXTRA_ARGS=()
if [[ -n "${EXTRA_CLI_ARGS:-}" ]]; then
  read -r -a EXTRA_ARGS <<< "${EXTRA_CLI_ARGS}"
fi

exec "${NUMA_PREFIX[@]}" /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path "$MODEL_PATH" --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": true,"num_threads": 64}' \
  --trust-remote-code --host "$WORKER_HOST" --port "$PORT" --tp-size 4 \
  --context-length 262144 --kv-cache-dtype fp8_e4m3 --mem-fraction-static 0.85 \
  --chunked-prefill-size "$CHUNKED_PREFILL" --max-running-requests "$MAX_RUNNING" \
  --cuda-graph-max-bs "$CUDA_GRAPH_MAX_BS" --schedule-conservativeness 1.0 \
  --dist-timeout 1800 --watchdog-timeout 600 \
  --reasoning-parser deepseek-v4 --tool-call-parser deepseekv4 \
  "${SPEC_ARGS[@]}" "${EXTRA_ARGS[@]}" \
  --enable-metrics --enable-cache-report --disable-flashinfer-autotune
```

#### （2）方案 A2：`start_dsv4_0731_dp4ep4_1221b.sh`（显式对齐 `1221B` 42 项导出变量 + `PORT` + 9 项 DP/DeepEP 参数）

```bash
#!/usr/bin/env bash
# 文件名: start_dsv4_0731_dp4ep4_1221b.sh
# 注: ep_config.json 由海光权重包随附或从现网同版实例导出置于 ${MODEL_PATH}/ep_config.json。
# 注: 0731 分支在 --deepep-mode auto 下 Prefill 走 DeepEP Normal 模式，DISPATCH_TOKENS=128 约束的是 Decode 低延迟验证槽位 ceil(mrr/4)*(b+1) <= 128。
set -euo pipefail

if [[ -f /etc/profile.d/vendor.sh ]]; then
  set +eu
  source /etc/profile.d/vendor.sh
  set -eu
fi
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY DCU_VISIBLE_DEVICES

if [[ -n "${GPU_IDS:-}" ]]; then
  export HIP_VISIBLE_DEVICES="${GPU_IDS}"
  export CUDA_VISIBLE_DEVICES="${GPU_IDS}"
fi

MODEL_PATH="${MODEL_PATH:-/models/dsv4}"
DEEPEP_CONFIG="${DEEPEP_CONFIG:-${MODEL_PATH}/ep_config.json}"
WORKER_HOST="${WORKER_HOST:-127.0.0.1}"          # 同机前置 Router 默认 127.0.0.1；K8s 跨 Pod 设 0.0.0.0 并配 NetworkPolicy
PORT="${PORT:-8001}"
DSPARK_ENABLED="${DSPARK_ENABLED:-1}"
DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"      # 稳尾延迟收敛 2 (极差 <=0.4)；高吞吐可寻优 3 (静态参数，切档须重启)
MAX_RUNNING="${MAX_RUNNING:-32}"                 # 8/rank，峰值验证 8*(2+1)=24 <= 64 <= 128
CUDA_GRAPH_MAX_BS="${CUDA_GRAPH_MAX_BS:-64}"
CHUNKED_PREFILL="${CHUNKED_PREFILL:-8192}"       # DP4 下实效 2048/rank (大吞吐可选 16384)

# 完整显式导出 1221B 42 项平台模板变量（与 PORT 合计 43 项，对齐 topologies.json）+ 按端口隔离双 JIT 缓存路径
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export ROCSHMEM_DISABLE_HDP_FLUSH=1
export ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288
export ROCSHMEM_HEAP_SIZE=3173741824
export NCCL_IB_DISABLE=1
export DG_JIT_CACHE_DIR="${DG_JIT_CACHE_DIR:-/root/.cache/deep_gemm/p${PORT}}"
export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-/root/.triton/cache/p${PORT}}"
mkdir -p "$DG_JIT_CACHE_DIR" "$TRITON_CACHE_DIR"

export SGLANG_OPT_USE_FUSED_STORE_CACHE=false
export SGLANG_OPT_USE_FUSED_HASH_TOPK=true
export SGLANG_OPT_SWIGLU_CLAMP_FUSION=false
export SGLANG_TOPK_TRANSFORM_512_TORCH=false
export SGLANG_OPT_USE_JIT_KERNEL_FUSED_TOPK=true
export SGLANG_JIT_DEEPGEMM_PRECOMPILE=0
export SGLANG_USE_AITER_AG=0
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK="${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK:-128}"
export SGLANG_ROCM_USE_AITER_MOE=1
export SGLANG_ROCM_USE_AITER_TILELANG_MHC=1
export SGLANG_USE_OPT_CAT=1
export SGLANG_USE_FUSED_MLA_CAT=1
export SGLANG_USE_LIGHTOP=1
export SGLANG_USE_LIGHTOP_GROUP_FP8_QUANT=1
export SGLANG_USE_LIGHTOP_TOPK_IDS_POSTPROCESS=1
export SGLANG_USE_LIGHTOP_EP_MOE_ALIGN=1
export SGLANG_USE_LIGHTOP_EP_SCATTER=1
export SGLANG_USE_LIGHTOP_EP_GATHER=1
export SGLANG_USE_DPSKV4_LIGHTOP_QUANT_K_CACHE=1
export SGLANG_USE_DPSKV4_LIGHTOP_RMSNORM=1
export SGLANG_USE_FUSED_DPSKV4_SILU_MUL_FP8_QUANT=1
export SGLANG_USE_FUSED_DPSKV4_QNORM_ROPE_KV_ROPE_QUANT=1
export SGLANG_USE_LINEAR_BF16_FP32_USE_BLASLT=1
export SGLANG_APPLY_CONFIG_BACKUP=none
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1
export SGLANG_OPT_FLASHMLA_SPARSE_PREFILL=1
export SGLANG_USE_FP8_W8A8_MOE=1
export SGLANG_USE_DEEPGEMM_MOE=1
export SGLANG_OPT_FP8_WO_A_GEMM=0

export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1

test -d "$MODEL_PATH"      || { echo "[FATAL] MODEL_PATH 不存在: $MODEL_PATH" >&2; exit 1; }
[[ -s "$DEEPEP_CONFIG" ]] || { echo "[FATAL] ep_config.json 缺失: $DEEPEP_CONFIG" >&2; exit 1; }

SPEC_ARGS=()
SPEC_MULT=1
if [[ "$DSPARK_ENABLED" == "1" ]]; then
  [[ "$DSPARK_BLOCK_SIZE" -ne 5 ]] || { echo "[FATAL] 严禁使用 block_size=5" >&2; exit 1; }
  SPEC_MULT=$(( DSPARK_BLOCK_SIZE + 1 ))
  SPEC_ARGS=(
    --speculative-algorithm DSPARK --speculative-draft-model-path "$MODEL_PATH"
    --speculative-dspark-block-size "$DSPARK_BLOCK_SIZE"
    --speculative-moe-a2a-backend deepep --speculative-moe-runner-backend deep_gemm
  )
else
  unset SGLANG_RAGGED_VERIFY_MODE SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS \
        SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD SGLANG_DSPARK_ENABLE_MULTI_STREAM \
        SGLANG_DSPARK_FAST_KERNEL SGLANG_DSPARK_FAST_SAMPLING || true
fi

PER_RANK_MRR=$(( (MAX_RUNNING + 3) / 4 ))
VERIFY_SLOTS=$(( PER_RANK_MRR * SPEC_MULT ))
[[ "$VERIFY_SLOTS" -le "$SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK" ]] || {
  echo "[FATAL] DeepEP 低延迟验证越界: ${VERIFY_SLOTS} > ${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK}" >&2; exit 1
}
[[ "$VERIFY_SLOTS" -le "$CUDA_GRAPH_MAX_BS" ]] || {
  echo "[FATAL] Decode 静态图越界: ${VERIFY_SLOTS} > CUDA_GRAPH_MAX_BS (${CUDA_GRAPH_MAX_BS})" >&2; exit 1
}

NUMA_PREFIX=()
if [[ -n "${NUMA_NODE:-}" ]]; then
  if command -v numactl >/dev/null 2>&1 && numactl --cpunodebind="$NUMA_NODE" --membind="$NUMA_NODE" true 2>/dev/null; then
    NUMA_PREFIX=(numactl "--cpunodebind=${NUMA_NODE}" "--membind=${NUMA_NODE}")
  else
    echo "[WARN] NUMA_NODE=${NUMA_NODE} 已指定但 numactl 不可用或受限，跳过进程级 NUMA 绑定" >&2
  fi
fi

# 默认不传 --schedule-conservativeness（DP-Attn 源码自动执行 *=0.3；二阶逃生通过 EXTRA_CLI_ARGS 追加，例如 EXTRA_CLI_ARGS="--schedule-conservativeness 3.0"）
EXTRA_ARGS=()
if [[ -n "${EXTRA_CLI_ARGS:-}" ]]; then
  read -r -a EXTRA_ARGS <<< "${EXTRA_CLI_ARGS}"
fi

exec "${NUMA_PREFIX[@]}" /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path "$MODEL_PATH" --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": true,"num_threads": 64}' \
  --trust-remote-code --host "$WORKER_HOST" --port "$PORT" \
  --tp-size 4 --dp 4 --ep 4 --enable-dp-attention --enable-dp-lm-head \
  --load-balance-method total_tokens \
  --moe-a2a-backend deepep --deepep-mode auto --deepep-config "$DEEPEP_CONFIG" \
  --moe-runner-backend deep_gemm \
  --context-length 262144 --kv-cache-dtype fp8_e4m3 --mem-fraction-static 0.85 \
  --chunked-prefill-size "$CHUNKED_PREFILL" --max-running-requests "$MAX_RUNNING" \
  --cuda-graph-max-bs "$CUDA_GRAPH_MAX_BS" --dist-timeout 1800 --watchdog-timeout 600 \
  --reasoning-parser deepseek-v4 --tool-call-parser deepseekv4 \
  "${SPEC_ARGS[@]}" "${EXTRA_ARGS[@]}" \
  --enable-metrics --enable-cache-report --disable-flashinfer-autotune
```

#### （3）方案 A3（`DTK 26.10` 理论极限轨道）：整机 `1 × (DP8+EP8)`（拆分 `vLLM` 原生 DP 与 `sglang-das 0.5.23+` 双接入路线）

> **协议与前缀路由硬约束**：`sglang-router --dp-aware` 与 Gate-0 `/get_server_info` 为 SGLang 专有协议，**不可前置在 `vllm serve --data-parallel-size 8` 之前**。同时，标准 `vLLM 0.28.1/0.33.0` 原生 DP 协调器不具备跨 8 Rank 前缀树亲和路由（长文多轮可能退化为 `~1/8` 随机命中），故无前缀亲和的原生 `vLLM DP8` 仅适用吞吐/冷启基线评估；`§4.2` 中的 `85%` 热前缀命中目标须依托 **`sglang-das 0.5.23+ + sglang-router --dp-aware`**（Worker 听 `127.0.0.1:8001`）或经实证具备 DP 前缀亲和路由的 `vllm-plugin-das` 版本。待海光正式交付 `DTK 26.10` 版 `sglang-das 0.5.23+` 后，`A3_SGL` Worker 启动脚本直接复用 `start_dsv4_0731_dp4ep4_1221b.sh` 模板，将 `--tp-size / --dp / --ep` 同步升至 `8`、`MAX_RUNNING=64`（`PER_RANK_MRR=$(( (MAX_RUNNING + 7) / 8 ))`）、替换 8 卡 `ep_config.json` 并留空单 Socket `NUMA_NODE` 即可接入下方 `ROUTER_PROFILE=A3_SGL`。

```bash
#!/usr/bin/env bash
# 文件名: start_dsv4_0731_dp8ep8_vllm_dtk2610.sh
# 仅在升级 rock-6.4.2-V2.1.0 + 通过 S0Auditor (driver_audit.dtk2610_ready==True) 的 8×BW1100 节点、DTK 26.10 vLLM 容器内以 bash -lc 执行
# 推荐镜像: <internal-registry>/hygon/vllm:0.33.0-ubuntu22.04-dtk2610-py3.12 (或 0.28.1)，宿主机须按 §5.1 挂载 /root/.cache/vllm 与 /root/.cache/deep_gemm
set -euo pipefail

if [[ -f /etc/profile.d/vendor.sh ]]; then
  set +eu
  source /etc/profile.d/vendor.sh
  set -eu
fi
unset TRITON_HIP_CLANG_PATH http_proxy https_proxy HTTP_PROXY HTTPS_PROXY DCU_VISIBLE_DEVICES

export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export NCCL_IB_DISABLE=1
export ROCSHMEM_DISABLE_HDP_FLUSH=1
export ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288
export ROCSHMEM_HEAP_SIZE=3173741824
export DG_JIT_CACHE_DIR="${DG_JIT_CACHE_DIR:-/root/.cache/deep_gemm}"
export VLLM_CACHE_ROOT="${VLLM_CACHE_ROOT:-/root/.cache/vllm}"
export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-/root/.triton/cache}"
# 生产默认关闭 DEV_MODE=0（严禁对外暴露无鉴权 /reset_prefix_cache /sleep /collective_rpc）；仅隔离压测网显式设 1
export VLLM_SERVER_DEV_MODE="${VLLM_SERVER_DEV_MODE:-0}"

MODEL_PATH="${MODEL_PATH:-/models/dsv4}"
WORKER_HOST="${WORKER_HOST:-127.0.0.1}"          # 生产接 AI 网关白名单且 VLLM_SERVER_DEV_MODE=0 时可设 0.0.0.0
PORT="${PORT:-8000}"
# vLLM V1 (--data-parallel-size 8) 中两参数按 per-DP-Rank 独立生效（不同于 SGLang 全局自动除以 dp_size）：
# 单 Rank 16 路等效整机 128 路并发上限（为 C=64 留 2× 偏斜裕度，验证槽 16*(2+1)=48/Rank），
# 单 Rank 2048 分块等效整机 16384 预填充分块（控 S2b P95 <=50ms；大吞吐冷启压测可设为 4096）
MAX_NUM_SEQS="${MAX_NUM_SEQS:-16}"
MAX_NUM_BATCHED_TOKENS="${MAX_NUM_BATCHED_TOKENS:-2048}"

test -d "$MODEL_PATH" || { echo "[FATAL] MODEL_PATH 不存在: $MODEL_PATH" >&2; exit 1; }
if [[ "$VLLM_SERVER_DEV_MODE" == "1" && "$WORKER_HOST" == "0.0.0.0" && "${ALLOW_INSECURE_DEV_MODE:-0}" != "1" ]]; then
  echo "[FATAL] VLLM_SERVER_DEV_MODE=1 暴露无鉴权开发端点，禁止在 WORKER_HOST=0.0.0.0 下无保护启动（隔离压测网请显式传 ALLOW_INSECURE_DEV_MODE=1）" >&2
  exit 1
fi

# 原生 DP8 协调器直出（不挂 sglang-router --dp-aware；外层网关仅放行 /v1/*）
exec vllm serve "$MODEL_PATH" \
  --served-model-name deepseek-v4-flash \
  --host "$WORKER_HOST" --port "$PORT" \
  --trust-remote-code --enable-prefix-caching \
  --data-parallel-size 8 --enable-expert-parallel \
  --all2all-backend deepep_auto --moe-backend deep_gemm \
  --kv-cache-dtype fp8_e4m3 --block-size 256 \
  --max-model-len 262144 --gpu-memory-utilization 0.85 \
  --max-num-seqs "$MAX_NUM_SEQS" --max-num-batched-tokens "$MAX_NUM_BATCHED_TOKENS" \
  --speculative-config '{"method":"dspark","num_speculative_tokens":2,"draft_sample_method":"probabilistic"}' \
  --reasoning-parser deepseek_v4 --enable-auto-tool-choice --tool-call-parser deepseek_v4
```

### 5.3 离线加固 `sglang-router` 与 4 卡半机 K8s `StatefulSet` 编排

```bash
#!/usr/bin/env bash
# 文件名: start_dsv4_sgl_router.sh
# 强制挂本地权重只读目录 + HF_HUB_OFFLINE=1 + --model-path / --tokenizer-path (根治离线 sglang#29764 120s 假死)
# 仅适配 SGLang 路线：ROUTER_PROFILE=A1 (纯 TP4, 无 --dp-aware) | A2 (默认, DP4+EP4 双半机) | A3_SGL (sglang 0.5.23+ 单整机)
# 安全硬约束: 裸机 --network host 运行时，须在宿主机防火墙 (nftables/iptables) 仅放行 AI 网关/Prometheus 白名单 IP 访问 :8000 / :29000（阻断旁路直调 /add_worker /flush_cache /workers）
# K8s 环境复用 ./specs/1222/sgl-router/k8s-sgl-router.yaml + dns_worker_sync.py Sidecar 消费下方 Headless Service（追加本地模型只读卷与 HF_HUB_OFFLINE=1）
set -euo pipefail

export MODEL_DIR="${MODEL_DIR:-/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8}"
export ROUTER_IMAGE="${ROUTER_IMAGE:-<internal-registry>/hygon/sglang-router:v0.3.2}"
ROUTER_PROFILE="${ROUTER_PROFILE:-A2}"

[[ "$ROUTER_IMAGE" != *"<internal-registry>"* ]] || { echo "[FATAL] 请设置真实的 ROUTER_IMAGE 地址" >&2; exit 1; }
test -d "$MODEL_DIR" || { echo "[FATAL] MODEL_DIR 不存在: $MODEL_DIR" >&2; exit 1; }

DP_ARGS=()
case "$ROUTER_PROFILE" in
  A1)     WORKER_URLS=("http://127.0.0.1:8001" "http://127.0.0.1:8002") ;;
  A2)     WORKER_URLS=("http://127.0.0.1:8001" "http://127.0.0.1:8002"); DP_ARGS=(--dp-aware) ;;
  A3_SGL) WORKER_URLS=("http://127.0.0.1:8001"); DP_ARGS=(--dp-aware) ;;
  *)      echo "[FATAL] 未知 ROUTER_PROFILE=$ROUTER_PROFILE (仅支持 A1 / A2 / A3_SGL；vLLM A3 禁挂本 Router)" >&2; exit 1 ;;
esac
if [[ -n "${WORKER_URLS_OVERRIDE:-}" ]]; then
  read -r -a WORKER_URLS <<< "${WORKER_URLS_OVERRIDE//,/ }"
fi

unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
docker run -d --name dsv4-sgl-router \
  --restart unless-stopped --network host --cpus 4 --memory 8g \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e http_proxy="" -e https_proxy="" -e HTTP_PROXY="" -e HTTPS_PROXY="" \
  -v "${MODEL_DIR}:/models/dsv4:ro" \
  "$ROUTER_IMAGE" \
  --host 0.0.0.0 --port 8000 \
  --model-path /models/dsv4 --tokenizer-path /models/dsv4 \
  --worker-urls "${WORKER_URLS[@]}" \
  --policy cache_aware "${DP_ARGS[@]}" --cache-threshold 0.55 \
  --balance-abs-threshold 4 --balance-rel-threshold 1.5 \
  --eviction-interval 60 --max-tree-size 67108864 \
  --request-timeout-secs 3600 --prometheus-port 29000
```

> **K8s 复用 [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml) 必改 5 项覆盖清单**（该模板默认面向旧 `:8000` 端口与 `0.5` 阈值，直接照搬将无法连通）：
> 1. **`dns-worker-sync` Sidecar**：将 `WORKER_HEADLESS_DNS` 改为 `"dsv4-0731-dp4ep4-headless"`（`A1` 指向 TP4 Headless Service），并将 **`WORKER_PORT` 由 `"8000"` 改为 `"8001"`**；
> 2. **离线分词防假死**：给 `sgl-router` 容器挂载本地只读权重卷（`/models/dsv4:ro`），注入 `HF_HUB_OFFLINE=1` 与 `TRANSFORMERS_OFFLINE=1`，并在 `args` 追加 `--model-path /models/dsv4 --tokenizer-path /models/dsv4`；
> 3. **按池调整路由参数**：将 `--cache-threshold` 由 `"0.5"` 改为 `"0.55"`；部署 **`A1`（`2×纯 TP4`）时必须删除 `"--dp-aware"`**（`A2`/`A3_SGL` 保留 `--dp-aware`）；
> 4. **`1 Active + 1 Standby` 高可用边界**：部署两套独立 Router `Deployment` + `Service`（各自 `replicas: 1`），在外层 AI 网关配置为主备优先级上游组并探测 `/readiness` 实现单向故障切流（严禁直接给单 `ClusterIP` 设 `replicas: 2` 冒充主备；双活场景须在网关配 `X-Session-Id` 一致性哈希）；
> 5. **标签对齐 `NetworkPolicy`**：确保 Router Pod 携带 `app: dsv4-sgl-router`（或模板既有 `app: deepseek-v4-flash-sgl-router`），与下方 Worker `NetworkPolicy` 白名单一致。

```yaml
# k8s_dsv4_0731_halfnode.yaml (4 卡半机 StatefulSet + Headless Service + NetworkPolicy；稳定有序 Pod 名复用 NVMe JIT 缓存零泄漏 + Guaranteed QoS)
# 前置核验: (1) Kubelet NUMA 拓扑策略: 4卡/8卡混布共享节点池须统一配置 TopologyManager: restricted（4卡 Pod 自动收口单 NUMA，8卡 A3/V4.1 Pod 合法跨双 Socket）；仅通过 nodeSelector/污点与 8卡池隔离的纯 4卡专属池可启用 single-numa-node；
#           (2) /dev/mkfd 须由设备插件或 CDI 放行设备 cgroup（仅 hostPath CharDevice 无设备插件/CDI 授权仍会 EPERM），且 containerd 放开 LimitMEMLOCK=infinity；
#           (3) 资源键 hygon.com/dcu-bw1100 按智算平台实际设备插件域替换（须含域名前缀）；
#           (4) 启动脚本通过 ConfigMap dsv4-0731-scripts 挂载至 /workspace；下方已附最小 NetworkPolicy 仅放行 Router/监控访问 8001；
#           (5) K8s Router 复用 ./specs/1222/sgl-router/k8s-sgl-router.yaml + dns_worker_sync.py Sidecar 时须按上方 5 项必改清单覆盖；
#           (6) 若宿主机确存在 /usr/local/hyhal，可按需追加 type: Directory 只读卷（严禁 DirectoryOrCreate，防空目录遮蔽容器内 HAL）。
apiVersion: v1
kind: Service
metadata:
  name: dsv4-0731-dp4ep4-headless
spec:
  clusterIP: None
  publishNotReadyAddresses: false
  selector:
    app: dsv4-0731-dp4ep4
  ports:
    - name: http
      port: 8001
      targetPort: 8001
---
apiVersion: apps/v1
kind: StatefulSet
metadata:
  name: dsv4-0731-dp4ep4
spec:
  serviceName: dsv4-0731-dp4ep4-headless
  podManagementPolicy: Parallel
  replicas: 2 # 现网 ~1.5 TiB 物理机双半机满配 2×256Gi=512Gi；若在 256 GiB 最低配置物理机运行请改为 1
  updateStrategy:
    type: RollingUpdate # 逐个有序替换保 50% 在线且稳定复用 -0/-1 JIT 缓存（单机无冗余卡维护窗可用 OnDelete 控制停机节奏）
  selector:
    matchLabels:
      app: dsv4-0731-dp4ep4
  template:
    metadata:
      labels:
        app: dsv4-0731-dp4ep4
        routing-pool: dp4ep4-0731
    spec:
      terminationGracePeriodSeconds: 300
      containers:
        - name: sglang-worker
          image: <internal-registry>/hygon/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10
          command: ["bash", "-lc", "exec /workspace/start_dsv4_0731_dp4ep4_1221b.sh"]
          env:
            - name: WORKER_HOST
              value: "0.0.0.0"
            - name: POD_NAME
              valueFrom: { fieldRef: { fieldPath: metadata.name } }
          ports:
            - name: http
              containerPort: 8001
          securityContext:
            capabilities:
              add: ["SYS_PTRACE", "SYS_NICE", "IPC_LOCK"]
            seccompProfile:
              type: Unconfined
          resources:
            requests: { cpu: "64", memory: "256Gi", "hygon.com/dcu-bw1100": "4" } # 按平台实际设备插件域替换
            limits:   { cpu: "64", memory: "256Gi", "hygon.com/dcu-bw1100": "4" } # Guaranteed QoS
          lifecycle:
            preStop:
              exec: { command: ["sh", "-c", "sleep 25"] }
          startupProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 10
            failureThreshold: 180 # 30 分钟冷启保护，覆盖首次 Triton/DeepGEMM 冷编译
          readinessProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 10
            timeoutSeconds: 5
            failureThreshold: 2
          livenessProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 20
            timeoutSeconds: 10
            failureThreshold: 5
          volumeMounts:
            - { name: scripts, mountPath: /workspace, readOnly: true }
            - { name: dshm, mountPath: /dev/shm }
            - { name: hyhal, mountPath: /opt/hyhal, readOnly: true }
            - { name: model, mountPath: /models/dsv4, readOnly: true }
            - { name: dg-cache, mountPath: /root/.cache/deep_gemm, subPathExpr: "$(POD_NAME)" }
            - { name: triton-cache, mountPath: /root/.triton/cache, subPathExpr: "$(POD_NAME)" }
      volumes:
        - name: scripts
          configMap: { name: dsv4-0731-scripts, defaultMode: 0755 }
        - { name: dshm, emptyDir: { medium: Memory, sizeLimit: 32Gi } }
        - { name: hyhal, hostPath: { path: /opt/hyhal, type: Directory } }
        - { name: model, hostPath: { path: /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8, type: Directory } }
        - { name: dg-cache, hostPath: { path: /data/cache/dsv4_jit_cache/deepgemm, type: DirectoryOrCreate } }
        - { name: triton-cache, hostPath: { path: /data/cache/dsv4_jit_cache/triton, type: DirectoryOrCreate } }
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: dsv4-0731-worker-allow-router-and-mon
spec:
  podSelector:
    matchLabels:
      app: dsv4-0731-dp4ep4
  policyTypes:
    - Ingress
  ingress:
    - from:
        - podSelector:
            matchExpressions:
              - key: app
                operator: In
                values: ["dsv4-sgl-router", "deepseek-v4-flash-sgl-router"]
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: monitoring
      ports:
        - protocol: TCP
          port: 8001
```

---

## 六、 `V4-Flash` 纯文本 5 合 1 Gate-0 探针、六条 P0 红线与秒级逃生表

### 6.1 纯 Python 标准库 5 合 1 Gate-0 冒烟探针（零外部依赖，支持跨 Pod URL、思考链防截断与后置 Rank 极差核验）

```bash
python3 - << 'PY'
from __future__ import annotations

import concurrent.futures, http.client, json, os
from urllib.parse import urlsplit

ROUTER_HOST = os.environ.get("ROUTER_HOST", "127.0.0.1")
ROUTER_PORT = os.environ.get("ROUTER_PORT", "8000")
ROUTER_URL = os.environ.get("ROUTER_URL", f"http://{ROUTER_HOST}:{ROUTER_PORT}").rstrip("/")
_default_workers = ",".join(
    f"http://{ROUTER_HOST}:{p.strip()}"
    for p in os.environ.get("WORKER_PORTS", "8001,8002").split(",")
    if p.strip()
)
WORKER_URLS = [u.strip().rstrip("/") for u in os.environ.get("WORKER_URLS", _default_workers).split(",") if u.strip()]
MODEL = os.environ.get("SERVED_MODEL", "deepseek-v4-flash")
ENGINE = os.environ.get("ENGINE", "sglang")  # vLLM A3 路线传 ENGINE=vllm

def req_json(base_url: str, method: str, path: str, payload: dict | None = None) -> tuple[int, dict | str]:
    u = urlsplit(base_url)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = cls(u.hostname, u.port or (443 if u.scheme == "https" else 80), timeout=180)
    try:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, (u.path.rstrip("/") + path), body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            return resp.status, json.loads(raw)
        except json.JSONDecodeError:
            return resp.status, raw
    finally:
        conn.close()

def extract_cached_tokens(resp: dict) -> int:
    usage = resp.get("usage") or {}
    details = usage.get("prompt_tokens_details") or {}
    val = details.get("cached_tokens")
    if val is None:
        val = usage.get("cached_tokens")
    return int(val or 0)

def chat(payload: dict, *, allow_length: bool = False) -> dict:
    st, data = req_json(ROUTER_URL, "POST", "/v1/chat/completions", payload)
    assert st == 200 and isinstance(data, dict), f"HTTP {st}: {str(data)[:300]}"
    ch = data["choices"][0]
    msg = ch["message"]
    fr = ch.get("finish_reason")
    if not allow_length:
        assert fr != "length", (
            f"思考链耗尽 max_tokens 截断: finish_reason={fr}, "
            f"rc_len={len(msg.get('reasoning_content') or '')}, ct={msg.get('content')!r}"
        )
    return data

# [1/5] 入口就绪与 Worker 生效指纹硬断言（兼容 DSPARK_ENABLED=0 回滚，拦截静默回落 b=5 / 缺 DP/DeepEP 后端参数 / 错 ctx）
max_dp = 1
if ENGINE == "vllm":
    st_m, models = req_json(ROUTER_URL, "GET", "/v1/models")
    assert st_m == 200 and isinstance(models, dict), f"vLLM /v1/models 异常: {st_m}"
    mids = [m.get("id") for m in models.get("data", []) if isinstance(m, dict)]
    assert MODEL in mids, f"vLLM /v1/models 未暴露目标模型 {MODEL}: {mids}"
    print(f"[GATE0-1/5 PASS] vLLM /v1/models OK | models={mids}")
else:
    st_r, _ = req_json(ROUTER_URL, "GET", "/readiness")
    assert st_r == 200, f"Router /readiness 异常: {st_r}"
    for wu in WORKER_URLS:
        st_i, info = req_json(wu, "GET", "/get_server_info")
        assert st_i == 200 and isinstance(info, dict), f"Worker {wu} /get_server_info 异常: {st_i}"
        assert info.get("context_length") == 262144, f"Worker {wu} context_length 异常: {info.get('context_length')}"
        assert info.get("kv_cache_dtype") == "fp8_e4m3", f"Worker {wu} kv_cache_dtype 异常: {info.get('kv_cache_dtype')}"
        spec_algo = info.get("speculative_algorithm")
        blk = info.get("speculative_dspark_block_size")
        if spec_algo:
            assert blk in (2, 3), f"Worker {wu} DSPARK block_size 非法(禁止 5): {blk}"
        bs = info.get("cuda_graph_max_bs_decode") or info.get("cuda_graph_max_bs")
        assert bs is not None and int(bs) >= 64, f"Worker {wu} cuda_graph_max_bs 过小: {bs}"
        dp_sz = int(info.get("dp_size") or 1)
        max_dp = max(max_dp, dp_sz)
        if dp_sz > 1:
            assert info.get("enable_dp_attention") is True, f"Worker {wu} 未开 enable_dp_attention"
            assert info.get("enable_dp_lm_head") is True, f"Worker {wu} 未开 enable_dp_lm_head"
            assert info.get("load_balance_method") == "total_tokens", f"Worker {wu} load_balance_method 异常: {info.get('load_balance_method')}"
            assert info.get("moe_a2a_backend") == "deepep", f"Worker {wu} 缺失 deepep: {info.get('moe_a2a_backend')}"
            assert info.get("moe_runner_backend") == "deep_gemm", f"Worker {wu} 缺失 deep_gemm"
            if spec_algo:
                assert info.get("speculative_moe_a2a_backend") == "deepep", f"Worker {wu} 缺失 speculative deepep"
                assert info.get("speculative_moe_runner_backend") == "deep_gemm", f"Worker {wu} 缺失 speculative deep_gemm"
        print(f"[GATE0-1/5 PASS] Worker {wu} Fingerprint OK | dp={dp_sz} spec={spec_algo} b={blk} bs={bs} chunk_eff={info.get('chunked_prefill_size')}")

# [2/5] Router 两轮长前缀亲和命中 + 零 </think> 泄漏 / U+FFFD 校验（思考模型 max_tokens=2048）
prefix = "def module_anchor(x: int) -> int:\n    return x * 2\n" * 600
q = {"model": MODEL, "temperature": 0, "max_tokens": 2048,
     "messages": [{"role": "user", "content": prefix + "\n只输出 123*45+678 的整数结果"}]}
o1, o2 = chat(q), chat(q)
ct1 = o1["choices"][0]["message"].get("content") or ""
cached2 = extract_cached_tokens(o2)
assert "6213" in ct1 and "</think>" not in ct1 and "\ufffd" not in ct1, f"内容/标签异常: {ct1!r}"
if ENGINE == "vllm" and cached2 <= 1000:
    print(f"[GATE0-2/5 WARN] raw vLLM DP8 跨 Rank 前缀未命中 (cached_tokens={cached2})，无前缀亲和路由时属预期行为")
else:
    assert cached2 > 1000, f"Router 前缀亲和未命中 (cached_tokens={cached2})"
    print(f"[GATE0-2/5 PASS] Prefix Affinity & Clean Split | cached_tokens_turn2={cached2}")

# [3/5] 并发异构长短标识符零篡改探针 (拦截 sgl-project/sglang#34189)
tokens = [f"ID_bw1100_dsv4_r{i}_{'a1b2c3d4' * (i + 1)}" for i in range(4)]
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
    futs = [ex.submit(chat, {"model": MODEL, "temperature": 0, "max_tokens": 2048,
                             "messages": [{"role": "user", "content": f"原样精确复述该标识符，不加解释: {tok}"}]})
            for tok in tokens]
    for tok, fut in zip(tokens, futs):
        ct = fut.result()["choices"][0]["message"].get("content") or ""
        assert tok in ct, f"标识符篡改 (sgl-project/sglang#34189): expected={tok}, got={ct!r}"
print("[GATE0-3/5 PASS] Concurrent Identifier Fidelity OK (4/4)")

# [4/5] deepseekv4 结构化工具调用探针 + 多轮带 tools 原样回传 reasoning_content 续写校验
tools = [{"type": "function", "function": {"name": "check_hbm", "description": "Check HBM",
         "parameters": {"type": "object", "properties": {"node": {"type": "string"}}, "required": ["node"]}}}]
o_tc = chat({"model": MODEL, "temperature": 0, "max_tokens": 2048, "tools": tools, "tool_choice": "auto",
             "messages": [{"role": "user", "content": "请调用 check_hbm 查询 <bw1100-node-id> 显存。"}]})
tcs = o_tc["choices"][0]["message"].get("tool_calls") or []
assert len(tcs) >= 1 and tcs[0]["function"]["name"] == "check_hbm", f"工具调用未命中: {o_tc}"
o_fin = chat({"model": MODEL, "temperature": 0, "max_tokens": 2048, "tools": tools, "messages": [
    {"role": "user", "content": "请调用 check_hbm 查询 <bw1100-node-id> 显存。"},
    o_tc["choices"][0]["message"],
    {"role": "tool", "tool_call_id": tcs[0]["id"], "content": '{"hbm_pct": 81.5}'},
]})
fin_ct = o_fin["choices"][0]["message"].get("content") or ""
assert fin_ct.strip() and "</think>" not in fin_ct and "\ufffd" not in fin_ct, f"多轮续写异常: {fin_ct!r}"
print(f"[GATE0-4/5 PASS] Tool Calling (count={len(tcs)}) & Multi-Turn Reasoning Preservation OK")

# [5/5] 多前缀预热承压后复核 DP Rank 投机接受率极差（防止零流量或单 Rank 静默假绿）
if ENGINE == "vllm":
    print("[GATE0-5/5 SKIP] ENGINE=vllm 无 SGLang internal_states 接口，跳过后置 Rank 极差采样")
else:
    probe_n = max(8, max_dp * max(1, len(WORKER_URLS)) * 2)
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, probe_n)) as ex:
        list(ex.map(
            lambda i: chat(
                {"model": MODEL, "temperature": 0, "max_tokens": 1024,
                 "messages": [{"role": "user", "content": f"rank_spread_probe_{i}: 只输出整数 {i}"}]},
                allow_length=True,
            ),
            range(probe_n),
        ))
    for wu in WORKER_URLS:
        st_i, info = req_json(wu, "GET", "/get_server_info")
        assert st_i == 200 and isinstance(info, dict)
        ranks = info.get("internal_states") or []
        acc = [float(r["avg_spec_accept_length"]) for r in ranks
               if isinstance(r, dict) and r.get("avg_spec_accept_length") is not None]
        if info.get("speculative_algorithm") and int(info.get("dp_size") or 1) > 1:
            assert len(acc) >= 2, f"Worker {wu} DP>1 仅采集到 {len(acc)} 个 Rank 投机统计，拒绝假绿"
        skew = (max(acc) - min(acc)) if len(acc) >= 2 else 0.0
        assert skew <= 0.80, f"Worker {wu} DP Rank 接受率极差超 P0 红线: {skew:.3f} ({acc})"
        print(f"[GATE0-5/5 PASS] Worker {wu} Post-Traffic Rank Skew OK | ranks={len(acc)} skew={skew:.3f}")
PY
```

### 6.2 `V4-Flash` 运行契约、六条 P0 红线与秒级逃生表

- **运行契约**：① 开启 `DSPARK` 时严禁客户端传 `"return_logprob": true`；② 多轮带 `tools` 会话必须在历史 `assistant` 消息中原样回传 `reasoning_content`；③ 离线部署须确认模型目录只读不可变并通过 `SHA256SUMS` 校验。
- **六条 P0 红线（与 [0102 §5.1](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) 完全一致）**：① 单卡 HBM `≤ 92.0%`（绿区 `≤ 88%`）且宿主机/容器零新增 `cgroup OOM`；② `S2b 105K` 热 `TPOT P95 ≤ 50.0 ms`（绿区 `≤ 45 ms`，高混批 `r90 ≤ 70.0 ms`）；③ DP 各 Rank `avg_spec_accept_length` 极差 `≤ 0.80`（绿区 `≤ 0.40`）；④ **InferBench Study/CI 硬门禁**：`num_retracted_reqs` 增量 `== 0` 且 `error_count == 0`（对齐 `GuardrailPolicy`）；**线上生产值守告警红线**：窗口增量 `≤ 2` 且非偶发错误率 `≤ 0.5%`；⑤ 热前缀命中率 `≥ 75.0%`（绿区 `≥ 85%`）且 Router 转发延迟 `< 2.0 ms`；⑥ `</think>`/`U+FFFD`/空正文/`sgl-project/sglang#34189` 篡改 `== 0`，全量 `builtin-500-v1`（`quality_locked` 预设，相对同机 `DSPARK_ENABLED=0` 参考臂或冻结上线基线）智力回退 `≤ 0.5 pp`（`evalscope` 100 题抽样复测回退 `≤ 2.0 pp`）。

| 现场观测异常现象 | 第一顺位单变量逃生动作（无需重编镜像） |
| :--- | :--- |
| A1 纯 `TP4` 在 `0.5.18` 出现偶发 `U+FFFD` 乱码或并发挂死（`sgl-project/sglang#33614`） | 网关秒级切流至 **A2 (`DP4+EP4`，`attn_tp=1` 天然免疫)**，或设置 **`DSPARK_ENABLED=0`** 重启（脚本自动清理 `SGLANG_RAGGED_VERIFY_MODE` 与 5 项 `SGLANG_DSPARK_*` 回退无投机纯 `TP4`） |
| A2 各 Rank 接受率极差 `> 0.8` 或混批 `TPOT P95 > 50 ms` | 若曾调优为 `b=3` / `chunk=16384`，先锁回默认 `b=2` / `chunk=8192`；若已在默认值仍越线，按序执行二阶降级：① `MAX_RUNNING=24`（`6/rank`）→ ② 通过 `EXTRA_CLI_ARGS="--schedule-conservativeness 3.0"` 追加调度保守度（DP-Attn `*=0.3` 后实效 `0.9`）→ ③ `DSPARK_ENABLED=0` |
| 离线 `sglang-router` 启动 `/health` 挂死 `120 s`（`sgl-project/sglang#29764`） | 补齐 `-e HF_HUB_OFFLINE=1`、`unset http_proxy https_proxy` 与本地 `--model-path` / `--tokenizer-path` |
| 共享 `6K` System Prompt 导致新会话挤向单一 DP Rank（`S2d` 热点） | Router 切至打散档 `R_SPREAD`：`--cache-threshold 0.6 --balance-abs-threshold 2 --balance-rel-threshold 1.25` |

---

## 七、 下一阶段离线工程包、Study 编排蓝图与证据索引

- **范围边界（Non-Goals）**：本文档仅定义架构、参数与运行态验收标准；可执行离线脚本包、Study YAML 与引擎校验源码改动归属下一阶段工程交付（不涉及跨机 RoCE/IB EP、1M 满窗或 PD 分离）。
- **源码规则复用与真实改造点（对照仓库源码核验）**：
  - `inferbench/adapters/engines/sglang_rules.py`（L144–L161）**已实现** `DP_CHUNK_SCALE_MISMATCH`（`cli_chunk_int != eff_chunk_int * dp_size`），无需重复改造；
  - 下一阶段真正需改造的两处源码缺口：① `merge_effective_params`（`sglang_rules.py:52-67`）对 `cli_params` 补调 `normalize_server_info()`，同时在 `StudyValidator._resolved()`（`inferbench/application/study_validator.py:286-292`）同步执行 `NATIVE_TO_CANONICAL` 归一化，确保 Study YAML 传入原生键 `cuda_graph_max_bs_decode` / `speculative_dspark_block_size` 时既无法绕过 `CUDA_GRAPH_SLOT_EXCEEDED`，联调 `max_running_requests` 亦能命中 `LINKED_PARAM_PAIRS`（`study_validator.py:22`）不误报 `OFAT_CONFOUNDING_WARN`；② 保持 `EngineValidationRule.validate_static(self, cli_params, effective_server_info)`（`inferbench/ports/engine_rule_pack.py:14-16`）与 `StudyArm`（`inferbench/domain/study.py:553-582`）签名不变（不新增 `worker_env` 字段，严禁在控制面读 `os.environ`），将 `deepep_max_dispatch_tokens_per_rank`（默认 `128`）与 `enforce_prefill_deepep_dispatch`（默认 `False`）作为 `cli_params` 顶层键传入：`DEEP_EP_TOKEN_LIMIT_EXCEEDED`（`sglang_rules.py:135`）使用 `dispatch_limit = _positive_int(merged.get("deepep_max_dispatch_tokens_per_rank")) or 128`；新增 `DP_CHUNK_EXCEEDS_DEEPEP_DISPATCH` **仅在 `bool(merged.get("enforce_prefill_deepep_dispatch"))` 为真时触发 `error`**，操作数取 `per_rank_chunk = (cli_chunk_int // dp_size) if cli_chunk_int is not None else eff_chunk_int` 与 `dispatch_limit` 比对（确保 `0731` Normal-mode Prefill `8192/4=2048 > 128` 与既有 CI 单测 `tests/inferbench/test_study_domain.py:86-98` 保持 100% 兼容放行）；同步在 `test_study_domain.py` 新增 3 组单测（原生键归一化 + OFAT 联调不误报、参数化 `DISPATCH_TOKENS=2048` 放行/拦截、`enforce_prefill_deepep_dispatch` 门控隔离）；
  - Wave 3 `vLLM` A3 路线复用仓库既有 `inferbench/adapters/engines/vllm_rules.py`（`VLLMValidationRule` 当前覆盖 `max_num_seqs`/`max_num_batched_tokens`/`gpu_memory_utilization`/`num_speculative_tokens`，与 §5.2(3) 按 vLLM V1 per-DP-Rank 口径显式传入的 `--max-num-seqs 16 --max-num-batched-tokens 2048`（大吞吐档 `4096`）对齐；`data_parallel_size` 与 `all2all_backend` 校验作为可选二期增强；压测需清缓存时仅在隔离网段通过 `VLLM_SERVER_DEV_MODE=1` + `WORKER_HOST=127.0.0.1` 或 `ALLOW_INSECURE_DEV_MODE=1` 启用）。
- **下一阶段文件变更边界清单**：
  - `Create`: `docs/architecture/inference-optimization/specs/0102a-deepseek-v4-flash-bw1100/`（含 `docker_run_dsv4_0731_bw1100.sh` / `start_dsv4_0731_tp4_1221a.sh` / `start_dsv4_0731_dp4ep4_1221b.sh` / `start_dsv4_0731_dp8ep8_vllm_dtk2610.sh` / `start_dsv4_sgl_router.sh` / `k8s_dsv4_0731_halfnode.yaml` / `gate0_0102a.py` / `study_waves_1_3.yaml`，同机双半机用 `<node-id>-numa0` / `<node-id>-numa1` 避开整机租约锁）；
  - `Modify`: `inferbench/adapters/engines/sglang_rules.py`、`inferbench/application/study_validator.py` 及对应单测 `tests/inferbench/test_study_domain.py`；
  - `Delete`: 无。
- **核心验收波次**：`Wave 1`（`A1 chunk=4096` vs `8192`）、`Wave 2`（`A2 b=2` vs `b=3` + Router `0.55` vs `R_SPREAD`）、`Wave 3`（`A2 2×DP4+EP4` vs **`A3 1×DP8+EP8 @ DTK 26.10`** 容量与吞吐终极验收）。
- **关联资产与证据**：[0102 · 双模型对比总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) · [1221A 纯 TP4](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) · [1221B DP4+EP4](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md) · [1222 线上 AB 总纲](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) · [DTK 26.10 升级方案 (`0101`)](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) · [HYGON-AI Cookbook: DeepSeek-V4](https://github.com/HYGON-AI/inference-cookbook-das/blob/main/docs/model-deployment/vllm/deepseek-v4.md)。
