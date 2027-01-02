# 海光 BW1100（8×144.0 GiB）部署 DeepSeek-V4-Flash 与 DeepSeek-V4.1-Flash 最佳投产方案与理论性能目标

> **版本**：`v2.0-first-principles-hardened` ｜ **核验日期**：2027-01-02 ｜ **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ`，整机 `1,152.0 GiB` HBM3，单卡峰值 `354 TFLOPS` BF16 / `~850 TOPS` FP8·INT8，单卡显存带宽 `2.4 TB/s` / 整机 `19.2 TB/s`，双 NUMA Socket × 4 卡，机内 `HSW` 8×8 1-hop 专用全互联）
> **覆盖模型范围**：① 单 NUMA / 整机纯文本高吞吐代码主力 **`DeepSeek-V4-Flash (0731)`**（`284.0B` 总参 / `13.0B` 对称激活，`43` 层 `256` 专家 `Top-6` + `1` 共享专家，`CSA+HCA+mHC` + 同源 `DSpark`）；② 整机 8 卡综合智能与多模态并行 Agent 旗舰 **`DeepSeek-V4.1-Flash (1214)`**（`762.75B` 总参 = `40` 层非对称 CED MoE `384` 专家 `Top-6` + `2` 层 `196.61B` 静态 `Engram` + `3` 层非对称 `MTP/DSpark` `128` 专家 `Top-3` + `32` 层 `0.41B` 原生视觉塔 `deepseek_v41_vision`，`8.0B` 预填充 / `16.0B` 解码非对称激活，原生图文多模态 + 并行 Tool Calling）
> **统一容量与性能口径**：显存与主机内存严格采用 `1024` 二进制口径（`KiB / MiB / GiB`）；性能目标区分 **① 实测锚点**、**② 第一性原理校准纯解码稳态（`Steady-State Decode`）** 与 **③ 纯 HBM3 带宽无启动税物理上界（`Roofline UB`）**，全篇依据本机 `var/20261223.zip` 原始分片、`EXP-2026W51/W52` 证据仓、`P0-04/P1-09` 压测档案及 2027-01-02 上游官方规范逐项求证。

---

## 执行摘要：双模型生产定型与理论极限追求总裁决

在海光 `8 × 144.0 GiB` BW1100 节点上，结合底层张量几何、机内 `HSW 8×8 1-hop` 专网物理特性与宿主机 `2 MiB THP` 内存边界，**`DeepSeek-V4-Flash (0731)`** 与 **`DeepSeek-V4.1-Flash (1214)`** 的六套分级生产与理论极限轨道定型如下：

| 决策维度 | `DeepSeek-V4-Flash (0731)`（`284.0B-A13B` 成熟编码主力） | `DeepSeek-V4.1-Flash (1214)`（`762.75B` 多模态并行 Agent 旗舰） | 被证伪与淘汰路线（第一性原理与实测依据） |
| :--- | :--- | :--- | :--- |
| **业务定位与能力锚点** | 纯文本高确定性代码生成、IDE 补全与超长仓问答（AA 智能 `26.2`，`SWE-Verified 79.0%`，`GPQA 90.8%`，无幻觉率 **`64.0%`**） | 复杂多步自主 Agent、并行工具链编排与 UI/架构图视觉走查（**AA 智能 `40.0` 全场榜首**，`TB 4.1 56%` / `OSWorld 83.3%`；原生并行 Tool Call 缩短挂钟耗时 `40%–60%`） | 淘汰裸 `total_tokens` 无亲和 DP 轮询（命中率跌至 `26.9%–74.0%`）及隐式默认 `DSPARK b=5` |
| **锁定量化与精度轨道** | **唯一推荐**：`hygon/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8`（唯一 GPU 权重 `264.50 GiB` = `258.00 GiB` 路由 + `6.50 GiB` 非路由） | **生产主力（B1）**：`hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram`（唯一 GPU 权重 **`284.99 GiB`**，整机 `DP8+EP8` 单卡 **`44.35 GiB`** + 主机 `2 MiB THP` `~95.3 GiB`；海光实测 `HumanEval 99% / GSM8K 98%`）<br>**精度天花板（B3）**：`1214-Channel-FP8` + `Engram Host Table 2 MiB THP`（单卡 **`75.48 GiB`** + 主机 `~189.0 GiB`，要求 `RAM ≥ 768 GiB`） | **严禁未卸载 Engram 直跑 `FP8` (`98.60 GiB/卡`)**；**严禁对 `W4A8` 开启 `AITER`**（`SGLANG_USE_AITER=0`、`SGLANG_ROCM_USE_AITER_MOE=0`） |
| **锁定引擎与容器底座** | **现网主力（A1/A2）**：`sglang-das 0.5.18+dtk2604`<br>**理论极限（A3）**：`DTK 26.10`（`rock-6.4.2-V2.1.0`）+ `vLLM 0.28.1/0.33.0-dtk2610`（`DP8+EP8`）或 `sglang-das 0.5.23+` | **唯一生产锁死**：`sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4` 专用镜像（反向锁定 `DTK 26.04.1` 定制 `LightOp + Engram` 栈；宿主机升级 `rock-6.4.2-V2.1.0` 后仍向下兼容） | `V4.1` 严禁混用 `1221b` 通用 `0.5.18` 镜像（不识别 `deepseek_v41`），亦禁切未验证 `0.5.22-dtk2610`；全线容器必挂 `/dev/mkfd`、禁挂宿主机 `/opt/dtk`、移除 `--privileged` |
| **并行拓扑与理论极限** | **A1 低延迟池**：`2 × 纯 TP4`（整机 `8.12M` KV，单流 `56.5 tok/s`）<br>**A2 现网大池**：`2 × (TP4+DP4+EP4)`（整机 `27.01M` KV，`3.33×`）<br>**A3 理论极限池（DTK 26.10）**：**`1 × (TP8·DP8·EP8)`**（单卡权重降至 `38.75 GiB`，整机 **`~57.0M` KV**，`C=64` 纯解码稳态 **`1,912 tok/s`**） | **B1 主推生产池**：**`1 × (TP8·DP8·EP8)` + `W4A8` + `Engram 2 MiB THP`**（净 KV `529.6–572.5 GiB`，`C=64` 纯解码稳态 **`1,632 tok/s`**）<br>**B3 精度极限池**：`1 × (TP8·DP8·EP8)` + `1214-FP8` + `THP`（净 KV `~298.6 GiB`，零反量化损失）<br>**B2-Fixed 容灾池**：坏卡降级 `TP4+DP4+EP4`（**`chunk=8192, DISPATCH=2048, mem=0.85, mrr=16, b=2`**） | **证伪原 `B2 (2×DP4EP4, chunk=32768, mem=0.80)`**：`78.72 GiB/卡` 令 KV 腰斩 `>55%`、双进程令宿主机 THP 翻倍至 `~190.6 GiB` 诱发 OOMKill、且 `32768/4 = 8192 > DISPATCH(2048)` 必崩 DeepEP |
| **投机解码与图捕获** | 显式锁 **`DSPARK b=2`**（`DP` 可寻优 `b=3`）+ `--cuda-graph-max-bs 64` + `SGLANG_RAGGED_VERIFY_MODE=static` | 显式锁 **`DSPARK b=3`**（`C ≥ 32` 高混批收敛 **`b=2`**）+ `--cuda-graph-max-bs-decode 64` + `--cuda-graph-backend-prefill disabled` | 严禁省略 `--speculative-dspark-block-size`（静默回落 `config.json` 默认 `b=5` 引发图桶溢出退回 Eager 与 DeepEP 越界） |
| **离线路由与 K8s 契约** | `sglang-router --policy cache_aware`（`DP` 必带 `--dp-aware --cache-threshold 0.55`）+ **离线 `--model-path`/`--tokenizer-path` + `HF_HUB_OFFLINE=1`** + K8s `Recreate` | 阶段一即前置离线加固版 `sglang-router --policy cache_aware --dp-aware --cache-threshold 0.5` + 免 RBAC DNS Sidecar + K8s `Recreate` | 未传 `--model-path` 的离线 `sglang-router` 触发 `sglang#29764` `120s` `/health` 阻塞；独占节点用 `RollingUpdate` 必死锁 `Pending` |

---

## 一、 双模型底层张量几何解剖与两起实机故障法医级复盘

### 1.1 `DeepSeek-V4-Flash (0731)` 与 `DeepSeek-V4.1-Flash (1214)` 精确张量几何对照

依据本机归档 `var/20261223.zip`（`config.json`、`model.safetensors.index.json` 共 `96,087` 个张量、`48` 个分片、`771,381,781,336 B = 718.41 GiB`）及 2027-01-02 上游官方架构白皮书交叉审计，两款模型的精确层、专家、视觉塔与 KV 几何如下（均原生支持 `1,048,576` 即 `1M` 上下文，单机 `8 × 144.0 GiB` 生产统一锁定 `--context-length 262144` 以收敛静态工作区显存）：

| 精确架构与张量维度 | `DeepSeek-V4-Flash (0731)` | `DeepSeek-V4.1-Flash (1214)`（原始 `config.json` + 分片核验） | 第一性原理工程含义 |
| :--- | :--- | :--- | :--- |
| **骨干层数与维度** | **`43` 层**（`H = 4096, I_moe = 2048`），同构 `CSA + HCA + mHC` + 同源 `DSpark` | **`40` 层因果编码-解码（CED）主干**（`H = 5120, I_moe = 2304`），`compress_ratios` 共 `43` 项 = `2×[0] + 18×[2] + 20×[1]` 主干 + `3×[0]` MTP；`mHC`（`hc_mult = 4`，20 步 Sinkhorn） | `V4.1` 第 `2..19` 共 `18` 层在 Prefill 期执行 `2×` 序列压缩，奠定非对称算力结构 |
| **路由与共享专家几何** | **`E = 256` 路由专家激活 `Top-6`**（单专家单 Token 命中率 $p = 6/256 = 2.34375\%$）+ `1` 共享专家 | **`E = 384` 路由专家激活 `Top-6`**（$p = 6/384 = 1/64 = 1.5625\%$，`sqrtsoftplus + noaux_tc`）+ `1` 共享专家 | 专家池扩大 `1.5×` 而激活数同为 `Top-6`，`V4.1` 在中小并发下更稀疏、高并发才逐步饱和 |
| **参数与权重精确拆分** | 路由 MoE `277.03B`（`258.00 GiB` FP8）+ 共享 `1.08B`（`1.01 GiB` FP8）+ 注意力/嵌入/DSpark `~5.89B`（`5.49 GiB`）= **`284.0B`（唯一 GPU 权重 `264.50 GiB` FP8）** | 主干路由 `543.58B`（`506.25 GiB` FP8 / `253.12 GiB` 纯 INT4）+ 43 层共享 `1.52B`（`1.42 GiB` FP8）+ **3 层非对称 MTP**（`target_layer_ids=[37,38,39]`，**`E_mtp=128 Top-3`**，`13.59B` = `6.33 GiB` 纯 INT4）+ **32 层 ViT**（`0.41B` = `0.77 GiB` BF16）+ **2 层 Engram**（`196.61B`）+ 非路由 `~7.04B` = **`762.75B`** | `V4.1` 剥离 `196.61B` 静态条件记忆表至主机内存后，W4A8 全模型唯一 GPU 权重仅 **`284.99 GiB`**（含标度），仅比 `V4-Flash` FP8 多 `20.5 GiB` |
| **静态条件记忆表（`Engram`）** | 无 | `layers.1`（`384,006,168 × 256`）+ `layers.14`（`384,016,682 × 256`）= **`196.61B`**：FP8 净荷 `183.11 GiB`（含标度 `~189.0 GiB`）；INT4 净荷 `91.56 GiB`（含标度 **`~95.3 GiB`**） | `2/3/4-gram` 哈希索引在输入 Token ID 阶段 100% 确定，支持 HIP 侧流经 PCIe 5.0 UVA 异步预取，掩盖宿主机访问延迟 |
| **单 Token 激活参数** | 预填充 **`13.0B`** / 解码 **`13.0B`**（稀疏比 `4.6%`） | **预填充 `8.0B` / 解码 `16.0B`** | `V4.1` 长上下文冷 Prefill 线性算力较 `V4-Flash` 降低 **`38.5%`**，解码推理深度提升 `23.1%` |
| **`CSA2` / MLA KV 几何与双口径占用** | 全层 MLA Latent KV（`fp8_e4m3`）：主干 **`~3,560 B/tok`**（`3.477 KiB/tok`）；集群实测运行时（含 Indexer + DSpark + 分页开销）= **`8.98 ~ 9.03 KiB/tok/Rank`** | 仅 **`4` 层 `kv_source_layer_ids=[2,8,14,20]`**（`512+64=576` 维，`2,8,14` 受 `2×` 压缩，等效 `2.5×576 = 1,440 elem/tok`）+ **`8` 层 `index_source_layer_ids=[2,8,14,20,24,28,32,36]`**（`128` 维，等效 `6.5×128 = 832 elem/tok`，`sliding_window=128`）：<br>① **上游 FP4 KV + FP4 Indexer 口径**：**`~890 B/tok`**（`0.869 KiB/tok`）<br>② **海光 `sglang-das` 运行时口径**（FP8 K-Cache + Indexer + 3 层 MTP 状态）：**`2.25 ~ 3.60 KiB/tok/Rank`** + 固定 `5%` `PAGED_MQA_LOGITS`（`7.20 GiB/卡`） | 即使按最保守的海光运行时口径（`3.60 KiB/tok/Rank`），单 Token HBM 综合占用仍较 `V4-Flash`（`9.03 KiB/tok/Rank`）缩减 **`2.51×`**（理想 FP4 口径达 `4.0×`） |
| **原生多模态与工具能力** | 纯文本（`text`）；顺序 Function Calling（`deepseekv4`） | 原生图文多模态（`32` 层 `deepseek_v41_vision`：`H=1024, I=2816, 16 heads, patch=14, downsample=3, max_image_tokens=1024`）；**原生并行 Tool Calling**（带空格 `<｜DSML｜invoke>` 标签） | 每张 `1080p` 截图最多仅占 `1,024` 视觉 tokens（在 `256K` 窗内占比 `<0.4%`），且多轮走查可命中视觉 RadixCache |

### 1.2 两起实机压测故障法医级复盘

1. **`DeepSeek-V4-Flash (0731)` 退役原版三大病灶（`EXP-2026W51-011 / W52-1221AB` 实证）**：
   - **隐式 `b=5` 触发 DeepEP 越界**：未显式传 `--speculative-dspark-block-size` 时回落默认值 `5`（验证步每请求占 `6` 槽位），叠加 `max_running_requests=100`（`25/Rank`）产生 `25 × 6 = 150 > 128`（`SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK`）越界与 4-Rank 接受率极差恶化（`1.275–1.975`）。
   - **静态图桶失配退回 Eager**：旧配置 `cuda_graph_max_bs=16` 在 `(5+1) × C_rank > 16`（单 Rank 并发 `>2`）时退出 HIP Graph，致 `128K C=4` 跌至 **`4.17 tok/s`**（`TPOT P95 = 1,212.7 ms`）；收敛 `b=2, bs=64` 后同场景跃升至 **`85.89 tok/s`（`+1,959%`）**，`105K C=8` 热 `TPOT P95` 从 `874.8 ms` 压至 **`65.2 ms`（`-92.5%`）**。
   - **无亲和 DP 轮询与标签泄漏**：裸 DP 轮询使 `4K` 缓存命中率跌至 `26.9%–74.0%`；未锁 `--reasoning-parser deepseek-v4` 曾在候选臂检出 `45` 处 `</think>` 泄漏。
2. **`DeepSeek-V4.1-Flash (1214)` 首版 `v1`（`P0-04`）四项真实配置根因还原**：
   - 审计 `var/20261223.zip/README.md` 原始 `v1` 启动命令证实，首版 `1017-FP8` 出现单卡 HBM **`97.15%`**（越过 `92.0%` P0 红线）、`r90` 混批 `TPOT P95 = 280.0 ms (+310.8%)`、`C=32` 仅 `155.9 tok/s` 的真实根因是四项叠加配置缺陷，**并非海光机内 `HSW 8×8 1-hop` 硬件互联瓶颈**：
     1. **未卸载 `~189.0 GiB` FP8 Engram 至主机大页**：整机 GPU 权重堆叠至 **`98.60 GiB/卡`**（仅权重即吞噬 `68.5%` HBM），叠加静态缓冲与激活直接击穿 `92%` 红线；
     2. **显式传入了 `--disable-radix-cache`**：导致 `04_prefix_r25..07_prefix_r90`（`90%` 共享前缀压测集）前缀命中率强制归零，每条请求重复冷算 `90%` Prefill 严重抢占解码周期；
     3. **`dspark_block_size=5` 撞上 `cuda_graph_max_bs_decode=32`**：整机 `C=32` 时任一 DP Rank 只需微偏至 `C_rank = 6`（`6 × (5+1) = 36 > 32`）即全量退出静态图退化为慢速 Eager；
     4. **`chunked_prefill_size=32768`（`4096/rank`）与 `DISPATCH_TOKENS=256` 严重失配**：引发 DeepEP 分块抖动与剧烈尾延迟毛刺。
   - **架构裁决**：修复上述四项缺陷后，依托海光 8 卡机内 **`HSW 8×8 1-hop` 专用全互联矩阵**（单机卡间通信不经过 CPU UPI/PCIe），整机 **`1 × (TP8·DP8·EP8)`** 是 `V4.1-Flash` 的物理最优拓扑。

---

## 二、 并行拓扑第一性原理交叉推演与六套分级架构矩阵

```mermaid
flowchart LR
    GW["企业级 AI 网关<br/>仅放行 /v1/* · X-Session-Id 一致性哈希粘性"]
    RTR["离线加固 sglang-router + 免 RBAC DNS Sidecar<br/>--policy cache_aware [--dp-aware] --model-path LOCAL (防 #29764)"]

    subgraph POOL_V41["整机 8×144.0 GiB 旗舰池：DeepSeek-V4.1-Flash (1214)"]
      B1["方案 B1（生产主推）：1×(TP8·DP8·EP8) + W4A8 + 2MiB THP<br/>44.35 GiB/卡 · 530–573 GiB 净 KV · C=64 稳态 1,632 tok/s"]
      B3["方案 B3（精度极限轨道）：1×(TP8·DP8·EP8) + 1214-FP8 + 2MiB THP<br/>75.48 GiB/卡 · ~299 GiB 净 KV · 需 768 GiB RAM · 零反量化税"]
      B2F["方案 B2-Fixed（4 卡坏卡容灾）：TP4+DP4+EP4 + W4A8 + THP<br/>78.72 GiB/卡 · chunk=8192 / DISPATCH=2048 / mem=0.85 / b=2"]
    end

    subgraph POOL_V4["编码主力池：DeepSeek-V4-Flash (0731 · FP8-w8a8)"]
      A1["方案 A1（1221A 低延迟池）：2×纯 TP4（单 NUMA 4 卡/实例）<br/>66.12 GiB/卡 · 整机 8.12M KV · C=1 单流 56.5 tok/s"]
      A2["方案 A2（1221B 现网大池）：2×(TP4+DP4+EP4)（DTK 26.04.1）<br/>71.00 GiB/卡 · 整机 27.01M KV (3.33×) · C=64 稳态 1,643 tok/s"]
      A3["方案 A3（DTK 26.10 理论极限）：1×(TP8·DP8·EP8)<br/>38.75 GiB/卡 · 整机 ~57.0M KV (7.02×) · C=64 稳态 1,912 tok/s"]
    end

    GW --> RTR
    RTR --> POOL_V41
    RTR --> POOL_V4
```

### 2.1 `DeepSeek-V4-Flash (0731)` 三套演进拓扑对比（A1 / A2 / A3）

| 评估维度 | **方案 A1：`1221A`（`2 × 纯 TP4`）** | **方案 A2：`1221B`（`2 × DP4+EP4`）** | **方案 A3（理论极限轨道）：`1 × DP8+EP8` @ `DTK 26.10`** |
| :--- | :--- | :--- | :--- |
| **引擎与驱动栈** | `sglang-das 0.5.18+dtk2604`（现网验证） | `sglang-das 0.5.18+dtk2604`（现网验证） | `rock-6.4.2-V2.1.0` + `DTK 26.10`（`vLLM 0.28.1/0.33.0-dtk2610` `deepep_auto + deep_gemm + dspark` 或 `sglang-das 0.5.23+`） |
| **单卡物理权重占用** | `66.12 GiB/卡`（整机存 2 份 = `528.99 GiB`） | `71.00 GiB/卡`（`64.50` 路由 + `6.50` `attn_tp=1` 非路由复制） | **`38.75 GiB/卡`**（`258.00/8 + 6.50`，消除整机 2 份重复路由权重，省 **`219.0 GiB` HBM**） |
| **整机净 KV 总量** | `8.12M tokens`（两份镜像池，每 4 卡 `4.06M`） | `27.01M tokens`（8 个独立 Rank，`3.33×` A1） | **`~57.0M tokens`**（8 个独立 Rank，**`2.11×` A2 / `7.02×` A1**） |
| **单流极致体感 (`C=1`)** | **`56.5 tok/s` (`17.7 ms`)**（实测 `56.8`） | `46.0 tok/s` (`21.7 ms`) | `47.8 tok/s` (`20.9 ms`) |
| **满载高并发 (`C=64`)** | 受默认 `mrr=16×2` 队列门控 | `1,643.2 tok/s` (`38.9 ms`) | **`1,912.3 tok/s` (`33.5 ms`)**（单卡专家访存带宽税直降 `-41.6%`，叠加 `DTK 26.10` `W8A8 GEMM +20%`） |
| **最佳适用边界** | 交互式 IDE 实时补全、低并发极致延迟 | `DTK 26.04.1` 存量池多租户防 KV 驱逐 | 已升级 `DTK 26.10` 节点（`S0Auditor dtk2610_ready == True`）的整机吞吐与长上下文天花板 |

### 2.2 `DeepSeek-V4.1-Flash (1214)` 三套分级拓扑对比（B1 / B3 / B2-Fixed）

| 评估维度 | **方案 B1（生产主推）：`1 × TP8·DP8·EP8` + `W4A8` + `THP`** | **方案 B3（精度天花板）：`1 × TP8·DP8·EP8` + `FP8` + `THP`** | **方案 B2-Fixed（坏卡容灾）：`TP4+DP4+EP4` + `W4A8` + `THP`** |
| :--- | :--- | :--- | :--- |
| **适用场景与定位** | **唯一默认整机 8 卡生产方案**：容量、吞吐、显存裕度三者全局最优 | **高保真事实问答 / 代码精审上限**：零 `W4A8` 反量化开销，100% 释放原生 FP8 精度（海光 Cookbook PR `#808/#834`） | **仅用于单节点出现坏卡/维护隔离时的 4 卡单 NUMA 降级容灾**（非 8 卡常规首选） |
| **单卡物理权重占用** | **`44.35 GiB/卡`**（`275.02/8 + 9.97`） | **`75.48 GiB/卡`**（`524.08/8 + 9.97`，仅占 `52.4%` HBM） | `78.72 GiB/卡`（`275.02/4 + 9.97`，较 B1 多 **`+34.37 GiB/卡`** 权重税） |
| **宿主机 `2 MiB THP` 内存** | **`~95.3 GiB`**（`~11.9 GiB/Rank`，`RAM ≥ 512 GiB` 稳跑，推荐 `768 GiB`） | **`~189.0 GiB`**（`~23.6 GiB/Rank`，**硬性要求 `RAM ≥ 768 GiB`**） | 单 4 卡进程 `~95.3 GiB`；若同机双 4 卡进程并跑则翻倍至 **`~190.6 GiB`**（硬性要求 `RAM ≥ 768 GiB`） |
| **整机净 KV 池（`mem=0.85..0.89`）** | **`529.6 ~ 572.5 GiB`**（海光运行时保守 `154M ~ 266M tokens`） | **`~298.6 GiB`**（`mem=0.85`，运行时保守 `86M ~ 139M tokens`，`HBM ≤ 89%`） | 单 4 卡 `~126 GiB`（双实例合计 `~252 GiB`，较 B1 腰斩 `>55%`） |
| **强制关键参数约束** | `chunk=8192 (1024/rank), DISPATCH=2048, mem=0.85~0.89, mrr=64, bs_decode=64, b=3 (高并发 b=2)` | `chunk=8192 (1024/rank), DISPATCH=2048, mem=0.85, mrr=64, bs_decode=64, b=2, 去掉 W4A8 HIPC 开关` | **必须设 `chunk=8192 (2048/rank), DISPATCH=2048, mem=0.85, mrr=16/实例, b=2`**；严禁原 `chunk=32768`（`8192/rank` 必崩 DeepEP）与 `mem=0.80` |

---

## 三、 统一二进制（`1024` 进制 `GiB`）显存账本与 KV 容量边界

### 3.1 `attn_tp=1` 非路由权重复制公式与全科目显存账本

在 SGLang `--enable-dp-attention --enable-dp-lm-head`（`attn_tp = 1`）模式下，**路由专家权重按 `EP` 切分，但非路由权重（`CSA2` 注意力投影、稀疏 `Indexer`、共享专家、词嵌入、`LM Head` 与 `32` 层 `ViT`）在每个 `DP Rank` 上各完整驻留 `1` 份**：

$$W_{\text{card}}(E_{\text{ep}}) = \frac{W_{\text{routed}}}{E_{\text{ep}}} + W_{\text{non-routed}}$$

- **`V4.1-Flash (1214)` `W4A8`**：$W_{\text{routed}} = 275.02\text{ GiB}$（主干 `268.20` + 3 层 MTP `6.82`，含分组标度），$W_{\text{non-routed}} = 9.97\text{ GiB}$（总唯一 GPU 权重 **`284.99 GiB`**）→ `EP=8` 得 **`44.35 GiB/卡`**（8 卡物理总占用 `354.80 GiB`），`EP=4` 得 **`78.72 GiB/卡`**。
- **`V4.1-Flash (1214)` `FP8+THP`**：$W_{\text{routed}} = 524.08\text{ GiB}$，$W_{\text{non-routed}} = 9.97\text{ GiB}$ → `EP=8` 得 **`75.48 GiB/卡`**。
- **`V4-Flash (0731)` `FP8`**：$W_{\text{routed}} = 258.00\text{ GiB}$，$W_{\text{non-routed}} = 6.50\text{ GiB}$ → 纯 `TP4` 得 `66.12 GiB/卡`，`DP4+EP4` 得 **`71.00 GiB/卡`**（精确吻合 `1221B` 单卡净 KV `29.08 GiB` 较 `1221A` `34.78 GiB` 少 `5.70 GiB/卡` 的实测差值），`DP8+EP8` 得 **`38.75 GiB/卡`**。

| 资源科目（二进制 `1 GiB = 1024^3 B`） | `V4-Flash` **A1** (`2×TP4`, `mem=0.85`) | `V4-Flash` **A2** (`2×DP4EP4`, `mem=0.85`) | `V4-Flash` **A3** (`1×DP8EP8`, `mem=0.85`) | `V4.1-Flash` **B1** (`W4A8+THP`, `0.85..0.89`) | `V4.1-Flash` **B3** (`FP8+THP`, `mem=0.85`) | `V4.1-Flash` **B2-Fixed** (`4卡容灾`, `mem=0.85`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| **单卡物理 HBM3 总量** | `144.00 GiB` | `144.00 GiB` | `144.00 GiB` | `144.00 GiB` | `144.00 GiB` | `144.00 GiB` |
| **静态分配预算 (`mem_fraction_static`)** | `122.40 GiB` | `122.40 GiB` | `122.40 GiB` | `122.40 ~ 128.16 GiB` | `122.40 GiB` | `122.40 GiB` |
| **其中：单卡物理驻留权重（含非路由复制）** | `66.12 GiB` | `71.00 GiB` | **`38.75 GiB`** | **`44.35 GiB`** | `75.48 GiB` | `78.72 GiB` |
| **其中：静态图 + `Paged MQA (5%)` + 工作区** | `21.50 GiB` | `22.32 GiB` | `22.55 GiB` | `11.85 ~ 12.25 GiB` | `9.60 GiB` | `12.18 GiB` |
| **其中：单卡净可用 KV Cache 池** | **`34.78 GiB`**（实测） | **`29.08 GiB`**（实测） | **`~61.10 GiB`** | **`66.20 ~ 71.56 GiB`** | **`~37.32 GiB`** | **`~31.50 GiB`** |
| **整机 8 卡有效独立 KV 显存** | `69.56 GiB`（2 镜像池） | `232.64 GiB`（8 独立池） | **`~488.80 GiB`**（8 独立池） | **`529.60 ~ 572.48 GiB`** | **`~298.56 GiB`** | `~126.0 GiB`/4卡 |
| **非静态余量（`ROCSHMEM`/RCCL/碎片）** | `21.60 GiB` | `21.60 GiB` | `21.60 GiB` | `15.84 ~ 21.60 GiB` | `21.60 GiB` | `21.60 GiB` |
| **宿主机 Engram `2 MiB THP` / `/dev/shm`** | `0 GiB` / `≤ 32 GiB` | `0 GiB` / `≤ 32 GiB` | `0 GiB` / `≤ 64 GiB` | **`~95.3 GiB`** / `≤ 64 GiB` | **`~189.0 GiB`** / `≤ 64 GiB` | `~95.3 GiB`/进程 |

### 3.2 双口径有效 KV 总 Token 数与各上下文阶梯 `85%` 安全并发驻留上限

- **`V4-Flash (0731)`**：按集群实测综合占用 `8.98 ~ 9.03 KiB/tok/Rank` 折算，整机有效总池为 **A1 `8.12M`**、**A2 `27.01M`（`3.33×`）**、**A3 `~57.0M`（`7.02×`）**。
- **`V4.1-Flash (1214)` 双口径透明核算**：上游 FP4 理论极限（`~890 B/tok`）对应 B1 `>620M tokens`；按海光 `sglang-das` 生产运行时（FP8 K-Cache + Indexer + 3 层 MTP 状态，**`2.25 ~ 3.60 KiB/tok/Rank`**）保守核算，**B1 整机净有效池为 `154.0M ~ 266.0M tokens`**，**B3 整机净有效池为 `86.9M ~ 139.1M tokens`**（单张 `1080p` 图像最多 `1,024` tokens，在 `64K/256K` 窗内对驻留路数影响 `< 1.6%`）。

| 等效会话上下文长度（含多模态图像 tokens） | `V4-Flash` **A1** (`2×TP4`) | `V4-Flash` **A2** (`2×DP4EP4`) | `V4-Flash` **A3** (`1×DP8EP8`) | `V4.1-Flash` **B1**（海光运行时最保守 `3.60 KiB/tok`） | `V4.1-Flash` **B3**（`FP8+THP` 保守 `3.60 KiB/tok`） |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **`32K`（常规代码 / 工具路由 / 4 张 UI 图）** | `210 路` | `700 路` | **`~1,478 路`** | **`≥ 3,995 路`**（理论上限 `≥ 6,900 路`） | **`≥ 2,250 路`** |
| **`64K`（多文件仓库重构 / 多轮图文走查）** | `105 路` | `350 路` | **`~739 路`** | **`≥ 1,997 路`** | **`≥ 1,125 路`** |
| **`128K`（长程编码 / 多步自主 Agent）** | `52 路` | `175 路` | **`~369 路`** | **`≥ 998 路`** | **`≥ 562 路`** |
| **`256K`（`262,144` 满窗全仓走查）** | `26 路`（易驱逐） | `87 路` | **`~184 路`** | **`≥ 499 路`**（仅受算力并发槽 `mrr=64~96` 约束） | **`≥ 281 路`** |

---

## 四、 第一性原理三层 Roofline 方程、Engram 预取机理与理论性能目标

### 4.1 精确专家访存饱和定律与 `Engram` 侧流异步预取物理方程

基于单卡 `2.4 TB/s` HBM3 带宽（有效效率 $\eta_{\text{BW}} \approx 0.72$，整机 `19.2 TB/s`）、单卡 `850 TOPS` FP8/INT8 算力（整机 `6,800 TOPS`）与机内 `HSW 8×8 1-hop` 专网建立三层校准模型：

1. **Prefill 阶段（算力受限 + 并行域几何修正）**：
   单条长度为 $L$ 的请求运算量 $O_{\text{prefill}}(L) = 2 P_{\text{act,prefill}} L + O_{\text{sparse-attn}}(L)$。`2 × TP4` 下单条请求落入 `1` 个 4 卡实例（`3,400 TOPS`）；`DP-Attention` 下注意力在 `attn_tp=1` 单卡计算，MoE FFN 经 DeepEP 分摊至 `EP` 卡。`V4.1` `8.0B` 非对称预填充（18 层 `2×` 序列压缩）叠加 `SGLANG_OPT_FLASHMLA_SPARSE_PREFILL=1`，将 `64K/256K` 冷启动延迟压至 `V4-Flash` 的 `1/2 ~ 1/4`。
2. **Decode 阶段（精确 Coupon-Collector 稀疏专家访存方程）**：
   设单次验证批内并发请求数为 $C$（在 `DP=D` 拓扑下每 Rank 并发 $C_{\text{rank}} = C / D$，验证 Token 数 $M_{\text{ep}} = C \cdot (b + 1)$，但 `EP=8` 整机单卡仅持有 `1/8` 路由专家）。在精确专家数 $E$ 与激活数 $K$ 下，单步从单张卡 HBM3 读取的去重路由专家字节数为：
   $$W_{\text{routed,card}}(M) = \frac{W_{\text{routed}}}{E_{\text{ep}}} \cdot \left[1 - \left(1 - \frac{K}{E}\right)^{M}\right]$$
   其中 **`V4-Flash` 代入 $K/E = 6/256 = 2.34375\%$**，**`V4.1-Flash` 代入 $K/E = 6/384 = 1/64 = 1.5625\%$**（3 层 MTP 另代入 $3/128$）。单轮“草稿 + 并行验证”完整周期耗时：
   $$T_{\text{cycle}}(M) = \frac{W_{\text{non-routed,card}} + W_{\text{routed,card}}(M) + B_{\text{KV,card}}(C, L)}{\eta_{\text{BW}} \cdot B_{\text{HBM3,card}}} + T_{\text{tile}}(M) + T_{\text{draft}}(b) + T_{\text{sync}} + T_{\text{engram,res}}$$
   - **关键高并发带宽反转定律**：在 `C = 32..64`（专家趋于饱和）时，`V4.1 W4A8`（B1）单卡路由专家总重仅 **`34.38 GiB/卡`**，而 `V4-Flash` 双半机（A2）高达 **`64.50 GiB/卡`**——B1 单卡高并发权重访存带宽税反比 A2 低 **`~30%`**，使其以 `762.75B / 40.0` 智能体量在 `C=64` 追平甚至紧咬 `284B` A2 吞吐！
   - **`Engram` 侧流异步 PCIe 5.0 UVA 预取物理机理**：`Engram` 仅依赖输入 Token ID 的 `2/3/4-gram` 确定性哈希，因此在进入 Layer 0 前即向独立 HIP 侧流派发 PCIe 5.0 UVA 异步拉取：`layers.1.engram` 与 `Embed + Layer 0` 重叠，`layers.14.engram` 与 `Layers 2..13` 完整重叠；开启 **`2 MiB THP`** 可将 `~95.3 GiB` 表的页表项减少 `512×`（根除 `4 KiB` 页 `10×` TLB Miss），离峰配合 **`iommu=pt` + 关闭 49 桥 PCIe `ACS`** 消除 IOMMU `1481` 页表翻译锁，使稳态解码残余暴露延迟 $T_{\text{engram,res}} < 2.0\text{ ms}$。
3. **三层性能输出口径**：
   - **① `Roofline UB`**：令 $T_{\text{sync}} = T_{\text{tile}} = T_{\text{engram,res}} = 0$ 的纯 HBM3 带宽物理极限上界；
   - **② `Steady-State Decode`**：计入内核发射、`DeepGEMM` Wave64 `M_tile=64`、草稿步长 $b$、平均接受长度 $\alpha \in [2.65, 3.05]$ 与 `HSW 1-hop` 逐层同步的第一性原理校准纯解码稳态吞吐 $\text{TPS} = 1000 \cdot C / \text{TPOT}$；
   - **③ `E2E Goodput`**：在真实 `4K/105K` 含 Prefill 摊销压测场景下与本机实测锚点直接对标的端到端产出目标。

### 4.2 Prefill 首字延迟（`TTFT`）理论推导与实测核验表

| 上下文与并发工况 | `V4-Flash` **A1** (`2×TP4`) | `V4-Flash` **A2** (`2×DP4EP4`) | `V4-Flash` **A3** (`1×DP8EP8`) | **`V4.1-Flash` B1 (`1×TP8·DP8·EP8 W4A8+THP`)** | 物理瓶颈与收益拆解 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`4K` 单流冷启 / `85%` 热命中** (`C=1`) | `0.08 s` 冷 / `0.05 s` 热 | `0.09 s` 冷 / `0.05 s` 热 | `0.08 s` 冷 / `0.05 s` 热 | **`0.04 ~ 0.06 s` 冷 / `0.04 s` 热** | 短文受限于调度底噪，全线亚百毫秒响应 |
| **`64K` 单流冷启 / `85%` 热命中** (`C=1`) | `3.05 s` 冷 / `0.49 s` 热 | `3.20 ~ 3.80 s` 冷 / `0.52 s` 热 | `2.80 ~ 3.30 s` 冷 / `0.45 s` 热 | **`1.65 s`（`1.50~2.20 s`）冷 / `0.28 s` 热** | `V4.1` `8.0B` 非对称预填充 + 稀疏 FlashMLA 降算力 `38.5%+` |
| **`105K` 高并发冷启**（单 4 卡 `C=8` / 整机 `C=16`） | 单 4 卡实测 `P50 = 55.8 s` | **单 4 卡实测 `P50 = 23.7 s`**（快 `2.35×`） | 理论 `19.5 ~ 22.0 s` | **理论 `14.5 ~ 18.5 s` 冷 / `0.25 ~ 0.60 s` 热** | `DP8` 8 路独立并行注意力消除串行分块排队 |
| **`256K` (`262K`) 单流冷启 / `85%` 热命中** (`C=1`) | `35.36 s` 冷 / `5.34 s` 热 | `28.0 ~ 34.0 s` 冷 / `4.80 s` 热 | `24.0 ~ 29.0 s` 冷 / `4.20 s` 热 | **`8.20 s`（`7.50~10.8 s`）冷 / `1.30 s` 热** | `CSA2` 压缩 + 稀疏块选择彻底压制 $O(L^2)$ 膨胀 |
| **多模态 `1080p` UI 图 + `16K` 文本** (`C=1`) | 不支持（纯文本） | 不支持（纯文本） | 不支持（纯文本） | **首轮 `0.38 ~ 0.55 s` / 第 2 轮视觉 Radix 命中 `0.09 ~ 0.14 s`（快 `3.8×`）** | `32` 层 `0.41B` ViT 编码仅 `~120 ms`，次轮经 `--dp-aware` 命中跳过 ViT + Prefill |

### 4.3 Decode 并发阶梯三层理论性能目标 vs 集群实测锚点总表（整机 `8 × 144.0 GiB`）

| 整机并发工况（`8 × BW1100`） | `V4-Flash` **A1** (`2×TP4`, `b=2`) | `V4-Flash` **A2** (`2×DP4EP4`, `b=2`) | `V4-Flash` **A3** (`1×DP8EP8 DTK26.10`, `b=2`) | **`V4.1-Flash` B1 (`1×TP8·DP8·EP8 W4A8+THP`)** | 物理对标与拐点结论 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`4K` 单流 `C=1`**<br>(`UB` / 稳态 `TPS`·`TPOT`) | `UB 349` ｜ **稳态 `56.5 / 17.7 ms`**<br>（单 4 卡实测 **`56.8 tok/s`**） | `UB 365` ｜ 稳态 `46.0 / 21.7 ms` | `UB 376` ｜ 稳态 `47.8 / 20.9 ms` | `UB 393` ｜ **稳态 `46.6 / 21.5 ms`** (`b=3`)<br>（`E2E ~42–45`；B3 FP8 `45.2 / 22.1 ms`） | A1 与实测锚点偏差仅 **`0.5%`**；`C=1` 纯 `TP4` 延迟最优 |
| **`4K` 低并发 `整机 C=2`** | `UB 698` ｜ **稳态 `113.0 / 17.7 ms`** | `UB 712` ｜ 稳态 `91.2 / 21.9 ms` | `UB 735` ｜ 稳态 `94.8 / 21.1 ms` | `UB 758` ｜ 稳态 **`91.3 / 21.9 ms`** (`b=3`) | 双半机独立无干扰，吞吐严格线性翻倍 |
| **`4K` 中并发 `整机 C=16`** | `UB 1,690` ｜ **稳态 `654.8 / 24.4 ms`**<br>（4K E2E `~474`；单 4 卡实测 `237.0`） | `UB 1,980` ｜ 稳态 `567.0 / 28.2 ms` | `UB 2,490` ｜ 稳态 `614.5 / 26.0 ms` | `UB 2,364` ｜ **稳态 `585.9 / 27.3 ms`** (`b=3`)<br>（`73.2 tok/s/卡`；4K E2E `~450–495`） | `V4.1` 凭借 `384E Top-6` 极低专家重叠率在 `C=16` 反超 `V4-Flash` A2 |
| **`4K` 满载 `整机 C=32`** | `UB 2,390` ｜ **稳态 `1,080.5 / 29.6 ms`**<br>（4K E2E **`~790–832`**；单 4 卡实测 `416.2`） | `UB 2,870` ｜ 稳态 `967.3 / 33.1 ms`<br>（加 `--dp-aware` 消除漂移） | `UB 3,920` ｜ **稳态 `1,075.1 / 29.8 ms`** | `UB 3,400` ｜ **稳态 `938.5 / 34.1 ms`** (`b=2`)<br>（4K E2E `~760–830`；**较 `v1` `155.9` 提升 `5.1×–6.0×`**） | A1 触及默认 `mrr=16×2` 上限；A3 与 A1 打平且拥有 `7.02×` KV |
| **`4K` 高并发 `整机 C=64`** | 超出默认 `mrr=32` 队列门控 | `UB 3,850` ｜ **稳态 `1,643.2 / 38.9 ms`**<br>（`205.4 tok/s/卡`；E2E `~1,250–1,380`） | `UB 5,680` ｜ **稳态 `1,912.3 / 33.5 ms`**<br>（`239.0 tok/s/卡`；E2E `~1,480–1,620`） | `UB 5,824` ｜ **稳态 `1,631.8 / 39.2 ms`** (`b=2`)<br>（`204.0 tok/s/卡`；E2E `~1,280–1,410`；B3 FP8 `~1,495`） | **高并发带宽反转**：B1 追平 A2；A3 靠 `38.75 GiB` 薄专家 + `DTK 26.10` 登顶 `1,912 tok/s` |
| **`105K` 长程热解码 `C=16`** | 稳态 `646.2 / 24.8 ms`<br>（单 4 卡实测热 `P50 18.95 / P95 65.2 ms`；`chunk=4096` 压 `P95 ≤ 45 ms`） | 稳态 `562.8 / 28.4 ms`<br>（`--dp-aware` + `chunk=2048/rank` 压 `P95 ≤ 45 ms`） | 稳态 `610.2 / 26.2 ms` | **稳态 `583.4 / 27.4 ms`** (`b=3`)<br>（较 `4K` 退化 **`< 0.5%`**） | `CSA2` 仅 4 层 Latent KV 令 `105K` 长程解码几乎零带宽退化 |

---

## 五、 双向交叉加固版离线容器脚本、免假死 Router 与 K8s `Recreate` 清单

> **安全与容器契约统一红线**：① 全线容器显式挂载 `/dev/kfd`、`/dev/mkfd`（若宿主机存在，防 `hy-smi` 报 `Open mkfd failed`）与 `/dev/dri`；② 仅只读挂载宿主机 `/opt/hyhal`（或 `/usr/local/hyhal`），**严禁挂载宿主机 `/opt/dtk`**；③ 移除 `--privileged`，以最小必要能力 `--cap-add=SYS_PTRACE --cap-add=SYS_NICE --ulimit memlock=-1:-1` 启动；④ 容器内以 `bash -lc` 显式 `source /etc/profile.d/vendor.sh`，同时设置 `HIP_VISIBLE_DEVICES`/`CUDA_VISIBLE_DEVICES` 并 `unset DCU_VISIBLE_DEVICES`；⑤ 挂载宿主机 NVMe 持久化 `DeepGEMM` / `Triton` JIT 缓存目录，避免切换 `DSPARK_BLOCK_SIZE` 引发反复冷编译。

### 5.1 `DeepSeek-V4.1-Flash (1214)` 加固容器与参数化启动脚本（一套兼容 B1 / B3 / B2-Fixed）

#### （1）宿主机前置核验与非特权 Worker 容器拉起

```bash
#!/usr/bin/env bash
# 文件名: docker_run_dsv41_1214_bw1100.sh
set -euo pipefail

export MODEL_DIR="${MODEL_DIR:-/models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram}"
export JIT_CACHE_DIR="${JIT_CACHE_DIR:-/data/cache/dsv41_jit_cache}"
export WORKER_IMAGE="${WORKER_IMAGE:-<internal-registry>/hygon/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4}"

test -d "$MODEL_DIR" || { echo "[FATAL] MODEL_DIR 不存在: $MODEL_DIR" >&2; exit 1; }
test -c /dev/kfd     || { echo "[FATAL] /dev/kfd 缺失" >&2; exit 1; }
mkdir -p "${JIT_CACHE_DIR}/deepgemm" "${JIT_CACHE_DIR}/triton"

# 核验 2 MiB 透明大页 (THP) 已启用 ([always] 或 [madvise])，保障 Engram 主机内存查找性能
grep -E '\[always\]|\[madvise\]' /sys/kernel/mm/transparent_hugepage/enabled >/dev/null || {
  echo "[WARN] 宿主机未启用 2 MiB THP，建议执行: echo always | sudo tee /sys/kernel/mm/transparent_hugepage/enabled" >&2
}

DEV_ARGS=(--device=/dev/kfd --device=/dev/dri)
[[ -c /dev/mkfd ]] && DEV_ARGS+=(--device=/dev/mkfd)

EXTRA_MOUNTS=()
[[ -d /usr/local/hyhal ]] && EXTRA_MOUNTS+=(-v /usr/local/hyhal:/usr/local/hyhal:ro)
[[ -d /opt/hyhal ]]       && EXTRA_MOUNTS+=(-v /opt/hyhal:/opt/hyhal:ro)
[[ -f /data/configs/deepep_IntraConfig.json ]] && EXTRA_MOUNTS+=(-v /data/configs/deepep_IntraConfig.json:/etc/sglang/deepep_IntraConfig.json:ro)

# 严禁挂载宿主机 /opt/dtk，严禁使用 --privileged
docker run -d --name dsv41-1214-worker \
  "${DEV_ARGS[@]}" \
  --group-add video \
  --cap-add=SYS_PTRACE \
  --cap-add=SYS_NICE \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1:-1 \
  --ipc=host \
  --network=host \
  "${EXTRA_MOUNTS[@]}" \
  -v "${JIT_CACHE_DIR}/deepgemm:/root/.cache/deep_gemm" \
  -v "${JIT_CACHE_DIR}/triton:/root/.triton/cache" \
  -v "${MODEL_DIR}:/models/dsv41:ro" \
  "$WORKER_IMAGE" sleep infinity
```

#### （2）容器内 Worker 启动脚本（自动探测 `deepseek-v41` 解析器 + 三档模式一键切换）

```bash
#!/usr/bin/env bash
# 文件名: start_dsv41_1214_worker.sh
# 模式参数:
#   DEPLOY_PROFILE=B1       (默认主推: 8卡 W4A8 + THP, mem=0.89/0.85, chunk=8192, mrr=64, b=3)
#   DEPLOY_PROFILE=B3       (精度上限: 8卡 FP8 + THP, 需 RAM>=768GiB, mem=0.85, chunk=8192, b=2)
#   DEPLOY_PROFILE=B2_FIXED (4卡坏卡容灾: 4卡 W4A8 + THP, mem=0.85, chunk=8192, DISPATCH=2048, mrr=16, b=2)
set -euo pipefail

[[ -f /etc/profile.d/vendor.sh ]] && source /etc/profile.d/vendor.sh
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY DCU_VISIBLE_DEVICES

DEPLOY_PROFILE="${DEPLOY_PROFILE:-B1}"
export PYTHONPATH="/home/sglang/sglang-das/python${PYTHONPATH:+:$PYTHONPATH}"
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_TIMEOUT_KEEP_ALIVE=900
export DG_JIT_CACHE_DIR="${DG_JIT_CACHE_DIR:-/root/.cache/deep_gemm}"
export TRITON_CACHE_DIR="${TRITON_CACHE_DIR:-/root/.triton/cache}"

# 单机 rocSHMEM / DeepEP 通信参数 (DISPATCH_TOKENS 必须 >= chunk / dp_size)
export ROCSHMEM_DISABLE_HDP_FLUSH=1
export ROCSHMEM_HEAP_SIZE=3173741824
export ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK="${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK:-2048}"

# 严禁开启与 V4.1 冲突的 AITER 路径
export SGLANG_OPT_SWIGLU_CLAMP_FUSION=false
export SGLANG_USE_AITER=0
export SGLANG_USE_AITER_AG=0
export SGLANG_ROCM_USE_AITER_MOE=0
export SGLANG_KVALLOC_KERNEL=0
export HSA_USERPTR_FOR_PAGED_MEM=0

# Engram Host Table 匿名主机大页卸载 (per_rank 不占 /dev/shm)
export SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE=1
export SGLANG_DSV41_ENGRAM_HOST_TABLE_LAYOUT=per_rank
export SGLANG_HCU_OPT_ENGRAM_GATE=1

# HCU LightOp / 稀疏 FlashMLA 融合算子
export SGLANG_USE_LIGHTOP=1
export SGLANG_USE_LIGHTOP_GROUP_FP8_QUANT=1
export SGLANG_USE_DPSKV4_LIGHTOP_QUANT_K_CACHE=1
export SGLANG_USE_DPSKV4_LIGHTOP_RMSNORM=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1
export SGLANG_OPT_FLASHMLA_SPARSE_PREFILL=1
export LIGHTOP_PREFILL_SPARSE_PREP_FUSION=3
export SGLANG_DSV4_HC_BF16X3_MIN_ROWS=4096
export SGLANG_HCU_FUSED_MHC_BOUNDARY=1
export SGLANG_DSV41_PAGED_MQA_LOGITS_FREE_MEM_FRACTION=0.05

case "$DEPLOY_PROFILE" in
  B1)
    export SGLANG_HCU_ENABLE_DSV41_W4A8_ENGRAM_LOAD_OPTIMIZATION=1
    export SGLANG_USE_W4A8_MASKED_HIPC=1
    export SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1
    TP_SIZE="${TP_SIZE:-8}"; DP_SIZE="${DP_SIZE:-8}"; EP_SIZE="${EP_SIZE:-8}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.89}"
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-64}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-3}"
    ;;
  B3)
    # 1214-Channel-FP8 + Engram Host Table (需宿主机 RAM >= 768 GiB)
    export SGLANG_USE_W4A8_MASKED_HIPC=0
    export SGLANG_USE_W4A8_CONTIGUOUS_HIPC=0
    TP_SIZE="${TP_SIZE:-8}"; DP_SIZE="${DP_SIZE:-8}"; EP_SIZE="${EP_SIZE:-8}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.85}"
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-64}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"
    ;;
  B2_FIXED)
    # 4 卡单 NUMA 坏卡容灾降级 (严禁传 chunk=32768 或 mem=0.80)
    export SGLANG_HCU_ENABLE_DSV41_W4A8_ENGRAM_LOAD_OPTIMIZATION=1
    export SGLANG_USE_W4A8_MASKED_HIPC=1
    export SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1
    TP_SIZE="${TP_SIZE:-4}"; DP_SIZE="${DP_SIZE:-4}"; EP_SIZE="${EP_SIZE:-4}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.85}"
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-16}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"
    ;;
  *)
    echo "[FATAL] 未知 DEPLOY_PROFILE=$DEPLOY_PROFILE (仅支持 B1 / B3 / B2_FIXED)" >&2; exit 1 ;;
esac

PORT="${PORT:-8001}"
MODEL_PATH="${MODEL_PATH:-/models/dsv41}"
SERVED_NAME="${SERVED_NAME:-deepseek-v4.1-flash-1214}"
CONTEXT_LENGTH="${CONTEXT_LENGTH:-262144}"
CUDA_GRAPH_MAX_BS_DECODE="${CUDA_GRAPH_MAX_BS_DECODE:-64}"

# 硬性防呆：拦截 b=5 隐式回落与 chunk/dp_size > DISPATCH_TOKENS 越界
[[ "$DSPARK_BLOCK_SIZE" -ne 5 ]] || { echo "[FATAL] 严禁使用 DSPARK_BLOCK_SIZE=5" >&2; exit 1; }
PER_RANK_CHUNK=$(( CHUNKED_PREFILL_SIZE / DP_SIZE ))
[[ "$PER_RANK_CHUNK" -le "$SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK" ]] || {
  echo "[FATAL] 单 Rank 分块 (${PER_RANK_CHUNK}) > DISPATCH_TOKENS (${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK})" >&2
  exit 1
}

# 自动探测镜像内注册的 V4.1 解析器名称（精准匹配带空格 <｜DSML｜invoke> 标签，兜底 auto）
detect_parser() {
  local kind="$1"; shift
  python3 - "$kind" "$@" << 'PY'
import sys
kind, candidates = sys.argv[1], sys.argv[2:]
reg = set()
try:
    if kind == "reasoning":
        from sglang.srt.parser.reasoning_parser import ReasoningParser
        reg = set(getattr(ReasoningParser, "DetectorMap", {}).keys())
    else:
        from sglang.srt.function_call.function_call_parser import FunctionCallParser
        reg = set(getattr(FunctionCallParser, "ToolCallParserEnum", {}).keys())
except Exception:
    pass
for c in candidates:
    if c in reg:
        print(c); sys.exit(0)
print("auto")
PY
}
REASONING_PARSER="${REASONING_PARSER:-$(detect_parser reasoning deepseek-v41 deepseek_v41 deepseek-v4)}"
TOOL_CALL_PARSER="${TOOL_CALL_PARSER:-$(detect_parser tool deepseek-v41 deepseek_v41 deepseekv41 deepseekv4)}"

exec sglang serve \
  --model-path "$MODEL_PATH" \
  --served-model-name "$SERVED_NAME" \
  --model-loader-extra-config '{"enable_multithread_load": true,"num_threads": 64}' \
  --tp-size "$TP_SIZE" \
  --dp-size "$DP_SIZE" \
  --ep-size "$EP_SIZE" \
  --enable-dp-attention \
  --enable-dp-lm-head \
  --host 0.0.0.0 \
  --port "$PORT" \
  --trust-remote-code \
  --context-length "$CONTEXT_LENGTH" \
  --chunked-prefill-size "$CHUNKED_PREFILL_SIZE" \
  --mem-fraction-static "$MEM_FRACTION_STATIC" \
  --cpu-offload-gb 0 \
  --dist-timeout 1800 \
  --watchdog-timeout 600 \
  --max-running-requests "$MAX_RUNNING_REQUESTS" \
  --cuda-graph-backend-prefill disabled \
  --cuda-graph-max-bs-decode "$CUDA_GRAPH_MAX_BS_DECODE" \
  --moe-runner-backend deep_gemm \
  --moe-a2a-backend deepep \
  --deepep-mode auto \
  --speculative-algorithm DSPARK \
  --speculative-dspark-block-size "$DSPARK_BLOCK_SIZE" \
  --speculative-moe-a2a-backend deepep \
  --speculative-moe-runner-backend deep_gemm \
  --reasoning-parser "$REASONING_PARSER" \
  --tool-call-parser "$TOOL_CALL_PARSER" \
  --enable-metrics \
  --enable-cache-report
```

### 5.2 `DeepSeek-V4-Flash (0731)` 加固脚本（A1 / A2 现网主力 & A3 `DTK 26.10` 极限命令）

#### （1）方案 A1：`1221A` 纯 `TP=4`（支持 `numactl` 权限自降级 + 双卡变量对齐）

```bash
#!/usr/bin/env bash
# 文件名: start_dsv4_0731_tp4_1221a.sh
# 整机双半机示例:
#   NUMA_NODE=0 GPU_IDS=0,1,2,3 PORT=8001 bash -lc ./start_dsv4_0731_tp4_1221a.sh
#   NUMA_NODE=1 GPU_IDS=4,5,6,7 PORT=8002 bash -lc ./start_dsv4_0731_tp4_1221a.sh
set -euo pipefail

[[ -f /etc/profile.d/vendor.sh ]] && source /etc/profile.d/vendor.sh
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY DCU_VISIBLE_DEVICES
export HIP_VISIBLE_DEVICES="${GPU_IDS:-0,1,2,3}"
export CUDA_VISIBLE_DEVICES="${HIP_VISIBLE_DEVICES}"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1

# DSpark 静态验证必需项，严禁 unset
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

MODEL_PATH="${MODEL_PATH:-/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8}"
PORT="${PORT:-8001}"
CHUNKED_PREFILL="${CHUNKED_PREFILL:-4096}"
MAX_RUNNING="${MAX_RUNNING:-16}"
CUDA_GRAPH_MAX_BS="${CUDA_GRAPH_MAX_BS:-64}"
NUMA_NODE="${NUMA_NODE:-0}"

NUMA_PREFIX=()
if command -v numactl >/dev/null 2>&1 && numactl --cpunodebind="$NUMA_NODE" --membind="$NUMA_NODE" true 2>/dev/null; then
  NUMA_PREFIX=(numactl "--cpunodebind=${NUMA_NODE}" "--membind=${NUMA_NODE}")
fi

exec "${NUMA_PREFIX[@]}" /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path "$MODEL_PATH" \
  --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": "true","num_threads": 64}' \
  --trust-remote-code \
  --host 0.0.0.0 \
  --port "$PORT" \
  --tp-size 4 \
  --context-length 262144 \
  --kv-cache-dtype fp8_e4m3 \
  --mem-fraction-static 0.85 \
  --chunked-prefill-size "$CHUNKED_PREFILL" \
  --max-running-requests "$MAX_RUNNING" \
  --cuda-graph-max-bs "$CUDA_GRAPH_MAX_BS" \
  --schedule-conservativeness 1.0 \
  --dist-timeout 1800 \
  --watchdog-timeout 600 \
  --reasoning-parser deepseek-v4 \
  --tool-call-parser deepseekv4 \
  --speculative-algorithm DSPARK \
  --speculative-draft-model-path "$MODEL_PATH" \
  --speculative-dspark-block-size 2 \
  --enable-metrics \
  --enable-cache-report \
  --disable-flashinfer-autotune
```

#### （2）方案 A2：`1221B` `TP4+DP4+EP4`（保留全部 9 项 DP+DeepEP 参数）

```bash
#!/usr/bin/env bash
# 文件名: start_dsv4_0731_dp4ep4_1221b.sh
set -euo pipefail

[[ -f /etc/profile.d/vendor.sh ]] && source /etc/profile.d/vendor.sh
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY DCU_VISIBLE_DEVICES
export HIP_VISIBLE_DEVICES="${GPU_IDS:-0,1,2,3}"
export CUDA_VISIBLE_DEVICES="${HIP_VISIBLE_DEVICES}"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK="${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK:-128}"
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1

MODEL_PATH="${MODEL_PATH:-/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8}"
DEEPEP_CONFIG="${DEEPEP_CONFIG:-${MODEL_PATH}/ep_config.json}"
PORT="${PORT:-8001}"
DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"
MAX_RUNNING="${MAX_RUNNING:-32}"                 # 8/rank，峰值验证 8*(2+1)=24 <= 128
CUDA_GRAPH_MAX_BS="${CUDA_GRAPH_MAX_BS:-64}"
CHUNKED_PREFILL="${CHUNKED_PREFILL:-8192}"       # DP4 下实效 2048/rank (高吞吐可选 16384)
NUMA_NODE="${NUMA_NODE:-0}"

[[ -s "$DEEPEP_CONFIG" ]] || { echo "[FATAL] ep_config.json 缺失: $DEEPEP_CONFIG" >&2; exit 1; }
[[ "$DSPARK_BLOCK_SIZE" -ne 5 ]] || { echo "[FATAL] 严禁使用 block_size=5" >&2; exit 1; }
PER_RANK_TOKENS=$(( (MAX_RUNNING / 4) * (DSPARK_BLOCK_SIZE + 1) ))
[[ "$PER_RANK_TOKENS" -le "$SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK" ]] || {
  echo "[FATAL] DeepEP 分发越界: ${PER_RANK_TOKENS} > ${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK}" >&2
  exit 1
}

NUMA_PREFIX=()
if command -v numactl >/dev/null 2>&1 && numactl --cpunodebind="$NUMA_NODE" --membind="$NUMA_NODE" true 2>/dev/null; then
  NUMA_PREFIX=(numactl "--cpunodebind=${NUMA_NODE}" "--membind=${NUMA_NODE}")
fi

# 不传 --schedule-conservativeness（DP-Attn 源码自动执行 *=0.3）
exec "${NUMA_PREFIX[@]}" /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path "$MODEL_PATH" \
  --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": "true","num_threads": 64}' \
  --trust-remote-code \
  --host 0.0.0.0 \
  --port "$PORT" \
  --tp-size 4 --dp 4 --ep 4 \
  --enable-dp-attention --enable-dp-lm-head \
  --load-balance-method total_tokens \
  --moe-a2a-backend deepep --deepep-mode auto --deepep-config "$DEEPEP_CONFIG" \
  --moe-runner-backend deep_gemm \
  --speculative-moe-a2a-backend deepep --speculative-moe-runner-backend deep_gemm \
  --context-length 262144 --kv-cache-dtype fp8_e4m3 --mem-fraction-static 0.85 \
  --chunked-prefill-size "$CHUNKED_PREFILL" --max-running-requests "$MAX_RUNNING" \
  --cuda-graph-max-bs "$CUDA_GRAPH_MAX_BS" \
  --dist-timeout 1800 --watchdog-timeout 600 \
  --reasoning-parser deepseek-v4 --tool-call-parser deepseekv4 \
  --speculative-algorithm DSPARK --speculative-draft-model-path "$MODEL_PATH" \
  --speculative-dspark-block-size "$DSPARK_BLOCK_SIZE" \
  --enable-metrics --enable-cache-report --disable-flashinfer-autotune
```

#### （3）方案 A3（`DTK 26.10` 理论极限轨道）：整机 `1 × (DP8+EP8)`（海光 Cookbook `vLLM` 认证命令）

```bash
# 仅在完成 rock-6.4.2-V2.1.0 + S0Auditor (dtk2610_ready==True) 升级的 8×BW1100 节点执行
vllm serve /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8 \
  --served-model-name deepseek-v4-flash \
  --data-parallel-size 8 --enable-expert-parallel \
  --all2all-backend deepep_auto --moe-backend deep_gemm \
  --kv-cache-dtype fp8_e4m3 --block-size 256 \
  --max-model-len 262144 --gpu-memory-utilization 0.85 \
  --speculative-config '{"method":"dspark","num_speculative_tokens":2,"draft_sample_method":"probabilistic"}' \
  --reasoning-parser deepseek_v4 --enable-auto-tool-choice --tool-call-parser deepseek_v4
```

### 5.3 离线加固版 `sglang-router`（根治 `sglang#29764` 120s 假死）与 K8s `Recreate` 约束

```bash
# 强制挂本地权重只读目录 + HF_HUB_OFFLINE=1 + --model-path / --tokenizer-path，防止内网断网访问 HF 导致 /health 挂死 120s
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
docker run -d --name bw1100-sgl-router \
  --restart unless-stopped \
  --network host \
  --cpus 4 --memory 8g \
  -e HF_HUB_OFFLINE=1 \
  -e TRANSFORMERS_OFFLINE=1 \
  -e http_proxy="" -e https_proxy="" -e HTTP_PROXY="" -e HTTPS_PROXY="" \
  -v "${MODEL_DIR}:/models/active:ro" \
  "${ROUTER_IMAGE:-<internal-registry>/hygon/sglang-router:v0.3.2}" \
  --host 0.0.0.0 \
  --port 8000 \
  --model-path /models/active \
  --tokenizer-path /models/active \
  --worker-urls "http://127.0.0.1:8001" \
  --policy cache_aware \
  --dp-aware \
  --cache-threshold 0.5 \
  --balance-abs-threshold 4 \
  --balance-rel-threshold 1.5 \
  --eviction-interval 60 \
  --max-tree-size 67108864 \
  --request-timeout-secs 3600 \
  --prometheus-port 29000
# 注：双半机双实例传入 "http://127.0.0.1:8001" "http://127.0.0.1:8002"；纯 TP4 (A1) 移除 --dp-aware。
```

**K8s 编排五项刚性约束**：
1. **发布策略锁死 `strategy.type: Recreate`**：独占 4 卡或 8 卡节点无多余空卡，`RollingUpdate (maxSurge=1)` 必死锁 `Pending`。
2. **Pod 内存与 `/dev/shm` 配额对齐**：4 卡 `V4-Flash` Pod 设 `memory: 256Gi~320Gi` + `/dev/shm 32Gi`；8 卡 `V4.1-Flash`（B1）设 `dcu-bw1100: 8`、`cpu: 128`、`memory: 640Gi~768Gi`（B3 必设 `768Gi`）、`/dev/shm sizeLimit: 64Gi`（避免超大 `emptyDir` 挤占 `per_rank` 匿名 THP 主机内存）。
3. **冷启动探针保护**：首次无 JIT 缓存加载 + `bs=64` 静态图捕获需 `6–12 分钟`（命中 NVMe JIT 缓存后 `< 4.5 分钟`），`startupProbe` 必配 `periodSeconds: 10 × failureThreshold: 90`（`15 分钟`）。
4. **免 RBAC 服务发现**：多 Pod 扩缩容时在 Router Pod 内伴生 `dns-worker-sync` Sidecar（`250m / 256Mi`）轮询 Worker Headless Service DNS A 记录，配合 `preStop` 排空实现存量长请求零断连。
5. **网关安全与粘性**：AI 网关仅对外放行 `/v1/*`（屏蔽 `/get_server_info`、`/metrics`）；多副本 Router 前置须按 `X-Session-Id` 做一致性哈希粘性（或 `1 Active + 1 Standby`），禁止无状态轮询分裂内存 Radix 树。

---

## 六、 6 合 1 零依赖 Gate-0 冒烟探针、六条 P0 红线与秒级逃生表

### 6.1 6 合 1 零外部依赖 Gate-0 验收探针（纯 Python 标准库 `http.client` + `zlib/struct` `1080p` PNG）

上线放行前须一次性通过全部 6 项断言：① `/get_server_info` + 8-Rank `avg_spec_accept_length` 极差；② Router 两轮长前缀 `--dp-aware` 亲和与零标签/乱码；③ `#34189` 并发异构标识符零篡改；④ 内存合成 `1080p` RGB PNG 两轮视觉 RadixCache 加速（`V4.1` 必测）；⑤ 原生并行 `tool_calls >= 2` + 具名 `tool_choice`（`#721`）；⑥ 多轮 `reasoning_content` 回传与禁 `return_logprob` 校验：

```bash
python3 - << 'PY'
import base64, concurrent.futures, http.client, json, os, struct, time, zlib

HOST = os.environ.get("ROUTER_HOST", "127.0.0.1")
PORT = int(os.environ.get("ROUTER_PORT", "8000"))
WORKER_PORT = int(os.environ.get("WORKER_PORT", "8001"))
MODEL = os.environ.get("SERVED_MODEL", "deepseek-v4.1-flash-1214")
TEST_MM = os.environ.get("TEST_MULTIMODAL", "1") == "1"

def req_json(port: int, method: str, path: str, payload: dict | None = None) -> tuple[int, dict | str, float]:
    t0 = time.perf_counter()
    conn = http.client.HTTPConnection(HOST, port, timeout=180)
    try:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        dt = time.perf_counter() - t0
        try:
            return resp.status, json.loads(raw), dt
        except json.JSONDecodeError:
            return resp.status, raw, dt
    finally:
        conn.close()

def chat(payload: dict) -> tuple[dict, float]:
    st, data, dt = req_json(PORT, "POST", "/v1/chat/completions", payload)
    assert st == 200 and isinstance(data, dict), f"HTTP {st}: {str(data)[:300]}"
    return data, dt

def make_1080p_png_b64() -> str:
    w, h = 1920, 1080
    # 纯标准库构造带高对比红/蓝/白几何块的合法 1080p RGB PNG (零 Pillow 依赖)
    row_top = b"\x00" + (b"\x1e\x40\xaf" * (w // 2)) + (b"\x05\x96\x69" * (w - w // 2))
    row_bot = b"\x00" + (b"\xf8\xfa\xfc" * (w // 2)) + (b"\xd9\x77\x06" * (w - w // 2))
    raw = row_top * (h // 2) + row_bot * (h - h // 2)
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, level=1)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")

# [1/6] Worker 运行态元信息与 DP Rank 投机接受率极差检查
st_i, info, _ = req_json(WORKER_PORT, "GET", "/get_server_info")
assert st_i == 200 and isinstance(info, dict), f"/get_server_info 异常: {st_i}"
ranks = info.get("internal_states") or []
acc = [r.get("avg_spec_accept_length") for r in ranks if isinstance(r, dict) and r.get("avg_spec_accept_length")]
skew = (max(acc) - min(acc)) if len(acc) >= 2 else 0.0
assert skew <= 0.80, f"DP Rank 接受率极差超 P0 红线: {skew:.3f}"
print(f"[GATE0-1/6 PASS] ServerInfo OK | chunk_eff={info.get('chunked_prefill_size')} | rank_skew={skew:.3f}")

# [2/6] Router 两轮长前缀 --dp-aware 亲和命中 + 零 </think>/U+FFFD 校验
prefix = "def module_anchor(x: int) -> int:\n    return x * 2\n" * 600
q = {"model": MODEL, "temperature": 0, "max_tokens": 128,
     "messages": [{"role": "user", "content": prefix + "\n只输出 123*45+678 的整数结果"}]}
o1, _ = chat(q)
o2, _ = chat(q)
ct1 = o1["choices"][0]["message"].get("content") or ""
cached2 = ((o2.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens", 0)
assert "6213" in ct1 and "</think>" not in ct1 and "\ufffd" not in ct1, f"内容/标签异常: {ct1!r}"
assert cached2 > 1000, f"Router 前缀亲和未命中 (cached_tokens={cached2})"
print(f"[GATE0-2/6 PASS] Prefix Affinity & Clean Split | cached_tokens_turn2={cached2}")

# [3/6] 并发异构长短标识符零篡改探针 (拦截 DSPARK #34189)
tokens = [f"ID_bw1100_gfx938_r{i}_{'a1b2c3d4' * (i + 1)}" for i in range(4)]
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
    futs = [ex.submit(chat, {"model": MODEL, "temperature": 0, "max_tokens": 256,
                             "messages": [{"role": "user", "content": f"原样精确复述该标识符，不加解释: {tok}"}]})
            for tok in tokens]
    for tok, fut in zip(tokens, futs):
        out, _ = fut.result()
        ct = out["choices"][0]["message"].get("content") or ""
        assert tok in ct, f"标识符篡改 (#34189): expected={tok}, got={ct!r}"
print("[GATE0-3/6 PASS] Concurrent Identifier Fidelity OK (4/4)")

# [4/6] 多模态 1080p PNG 两轮视觉 RadixCache 命中加速探针
if TEST_MM:
    img_url = f"data:image/png;base64,{make_1080p_png_b64()}"
    mm_msgs = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": img_url}},
        {"type": "text", "text": "简述图中主要色块分布，不超过30字。"},
    ]}]
    m1, dt1 = chat({"model": MODEL, "temperature": 0, "max_tokens": 128, "messages": mm_msgs})
    mm_msgs.append({"role": "assistant", "content": m1["choices"][0]["message"].get("content") or "已识别色块。"})
    mm_msgs.append({"role": "user", "content": "上半部分左侧是什么色系？一句话回答。"})
    m2, dt2 = chat({"model": MODEL, "temperature": 0, "max_tokens": 128, "messages": mm_msgs})
    mm_cached = ((m2.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens", 0)
    assert mm_cached > 0 and (m2["choices"][0]["message"].get("content") or "").strip(), f"视觉次轮异常: {m2}"
    print(f"[GATE0-4/6 PASS] 1080p Multimodal RadixCache OK | turn1={dt1:.2f}s turn2={dt2:.2f}s cached={mm_cached}")
else:
    print("[GATE0-4/6 SKIP] Pure-text model (TEST_MULTIMODAL=0)")

# [5/6] 原生并行 Tool Calling (count >= 2) + 具名 tool_choice (#721)
tools = [
    {"type": "function", "function": {"name": "check_hbm", "description": "Check HBM",
        "parameters": {"type": "object", "properties": {"node": {"type": "string"}}, "required": ["node"]}}},
    {"type": "function", "function": {"name": "check_thp", "description": "Check 2MiB THP",
        "parameters": {"type": "object", "properties": {"node": {"type": "string"}}, "required": ["node"]}}},
]
o_par, _ = chat({"model": MODEL, "temperature": 0, "max_tokens": 512, "tools": tools, "tool_choice": "auto",
                 "messages": [{"role": "user", "content": "请同时并行调用 check_hbm 和 check_thp 检查 <bw1100-node-id> 节点。"}]})
tc_par = o_par["choices"][0]["message"].get("tool_calls") or []
assert len(tc_par) >= 2, f"并行工具调用不足 2 路: {o_par}"
o_named, _ = chat({"model": MODEL, "temperature": 0, "max_tokens": 256, "tools": tools,
                   "tool_choice": {"type": "function", "function": {"name": "check_hbm"}},
                   "messages": [{"role": "user", "content": "检查 <bw1100-node-id> 显存。"}]})
tc_named = o_named["choices"][0]["message"].get("tool_calls") or []
assert len(tc_named) >= 1 and tc_named[0]["function"]["name"] == "check_hbm", f"具名 tool_choice 落入正文 (#721): {o_named}"
print(f"[GATE0-5/6 PASS] Parallel Tool Call (n={len(tc_par)}) & Named tool_choice OK")

# [6/6] 多轮带 tools 会话原样回传 reasoning_content 契约校验
msg_prev = o_par["choices"][0]["message"]
turn2_msgs = [
    {"role": "user", "content": "请同时并行调用 check_hbm 和 check_thp 检查 <bw1100-node-id> 节点。"},
    msg_prev,
    {"role": "tool", "tool_call_id": tc_par[0]["id"], "content": '{"hbm_pct": 84.2}'},
    {"role": "tool", "tool_call_id": tc_par[1]["id"], "content": '{"thp": "always"}'},
]
o_fin, _ = chat({"model": MODEL, "temperature": 0, "max_tokens": 256, "tools": tools, "messages": turn2_msgs})
fin_ct = o_fin["choices"][0]["message"].get("content") or ""
assert fin_ct.strip() and "</think>" not in fin_ct and "<｜DSML｜" not in fin_ct, f"多轮续写异常或 DSML 泄漏: {fin_ct!r}"
print("[GATE0-6/6 PASS] Multi-Turn Reasoning Preservation & Clean Final Answer OK")
PY
```

### 6.2 六条 P0 一票否决红线与三色监控水位

| 监控指标 | 绿区（健康稳态） | 黄区（预警观察） | **P0 红线（一票否决 / 立即回滚）** |
| :--- | :---: | :---: | :---: |
| **单卡 HBM 显存峰值（`/opt/hyhal/bin/hy-smi`）** | `≤ 88.0%` | `88.0% ~ 92.0%` | **`> 92.0%`** 或宿主机新增 `cgroup OOM` |
| **长程编码热解码 `TPOT P95`（`S2b 105K`）** | `≤ 45.0 ms` | `45.0 ~ 50.0 ms` | **`> 50.0 ms`**（混批 `r90 > 70.0 ms`） |
| **DP 各 Rank `avg_spec_accept_length` 极差** | `≤ 0.40` | `0.40 ~ 0.80` | **`> 0.80`**（跨 Rank 锁步严重失衡） |
| **请求回退重算数 `num_retracted_reqs` 增量** | `0` | `1 ~ 2` | **`> 2`** 或非偶发错误率 `> 0.5%` |
| **热前缀缓存命中率 / Router 转发延迟** | `≥ 85.0%` / `< 1.0 ms` | `75.0% ~ 85.0%` / `1.0 ~ 2.0 ms` | **`< 75.0%`** 或 Router 延迟 `≥ 2.0 ms` |
| **内容完整性与智力基线（`builtin-500-v1`）** | `0%` 异常 / 回退 `< 1.0 pp` | 回退 `1.0 ~ 2.0 pp` | **`</think>` / `<｜DSML｜` 泄漏、`U+FFFD`、空正文或 `#34189` 篡改 `> 0`** |

**四条运行契约补充**：① 开启 `DSPARK` 时严禁客户端传 `"return_logprob": true`；② 多轮带 `tools` 会话必须在历史 `assistant` 消息中原样回传 `reasoning_content`；③ 离峰维护窗统一执行 `iommu=pt` + 关闭 49 个 PCIe 桥 `ACS`，消除 `V4.1` Engram 主机 DMA 页表锁；④ `V4.1-Flash` 用于企业事实问答时必须挂载 RAG 引用校验以补齐 `36.0%` 无幻觉短板。

### 6.3 现场异常单变量秒级逃生速查表

| 现场观测异常现象 | 第一顺位单变量逃生动作（无需重编镜像） |
| :--- | :--- |
| `DP4`/`DP8` 下各 Rank 接受率极差 `> 0.8` 或混批 `TPOT P95 > 50 ms` | 将 `DSPARK_BLOCK_SIZE` 下调至 **`2`**；仍偏高则将单 Rank 分块缩至 `1024`（`V4-Flash` 缩 `2048`） |
| `V4.1-Flash` 图捕获 OOM 或运行期 HBM 越过 `92.0%` | 核验已传 `--context-length 262144`；将 `MEM_FRACTION_STATIC` 从 `0.89` 回调至 **`0.85`**（必要时 `CUDA_GRAPH_MAX_BS_DECODE` 降至 `32`） |
| `V4.1-Flash` 触发 `dispatch_tokens_per_rank` DeepEP 断言崩溃 | 核对 `CHUNKED_PREFILL_SIZE / DP_SIZE <= DISPATCH_TOKENS`，并将 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 从 `2048` 升至 **`4096`** |
| `V4-Flash` 纯 `TP4` 在 `0.5.18` 出现偶发 `U+FFFD` 或并发挂死（`#33614`） | 网关秒级切流至 **A2 (`DP4+EP4`，`attn_tp=1` 天然免疫)**，或临时移除 `--speculative-*` 回退无投机纯 `TP4` |
| `V4.1-Flash` 启动期报 `hipHostRegister` 失败或宿主机 OOMKill | 核验 `2 MiB THP` 已开、`--ulimit memlock=-1:-1`、`HSA_USERPTR_FOR_PAGED_MEM=0`，加载前执行 `sync && echo 3 > /proc/sys/vm/drop_caches` 释放陈旧页缓存（B3/双实例须配 `768 GiB RAM`） |
| 离线 `sglang-router` 启动 `/health` 挂死 `120 s`（`sglang#29764`） | 补齐 `-e HF_HUB_OFFLINE=1`、`unset http_proxy https_proxy` 及本地 `--model-path` / `--tokenizer-path` |
| 共享 `6K` System Prompt 导致新会话挤向单一 DP Rank（`S2d` 热点） | 将 `sglang-router` 切至打散档 `R_SPREAD`：`--cache-threshold 0.6 --balance-abs-threshold 2 --balance-rel-threshold 1.25` |

---

## 七、 下一阶段离线工程包与多波次 `InferBench Study` 衔接蓝图 & 证据索引

### 7.1 离线部署工程包与 Study YAML 编排契约（承接下一阶段生成）

待本主方案审阅确认后，将在独立工作树 `docs/architecture/inference-optimization/specs/0102-deepseek-v4-v41-bw1100/` 生成与 `0101-qwen4` / `0101-muse` 同构的离线工程包与 Study 套件，预置以下两项 `InferBench` 引擎规则适配契约：

1. **`SGLangValidationRule`（`inferbench/adapters/engines/sglang_rules.py`）适配**：
   - `DP_CHUNK_SCALE_MISMATCH` 显式区分 CLI 传参与运行态实效值：`effective_server_info.chunked_prefill_size == cli_chunk // dp_size`（防止将 `V4.1 B1` 传 `8192` 后 `/get_server_info` 返回 `1024` 误判为漂移）；
   - 将硬编码 `128` 的 DeepEP 分发校验阈值参数化为按环境变量 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 判定（`V4-Flash` `128` / `V4.1-Flash` `2048` 或 `4096`）。
2. **双半机逻辑节点拆锁与多波次 Study 编排**：
   - 对 `V4-Flash` 同机对称双半机 A/B 对照，按 `<node-id>-numa0` / `<node-id>-numa1` 逻辑节点映射（`device_indices: [0,1,2,3]` vs `[4,5,6,7]`）绕开整机独占租约锁冲突；
   - **Wave 1–4 建议波次**：`Wave 1`（`V4.1 B1`: `DSPARK b=3` vs `b=2`）、`Wave 2`（`V4.1 B1`: `chunk=8192` vs `16384` + `DISPATCH=4096`）、`Wave 3`（`V4.1 B1 W4A8+THP` vs `B3 FP8+THP` `768GiB` 精度与吞吐终极对决）、`Wave 4`（`V4-Flash A2 2×DP4EP4` vs `A3 1×DP8EP8 @ DTK 26.10` 容量与吞吐跃迁验收）。

### 7.2 仓内与上游权威证据索引

1. **仓内关联方案与原始档案**：
   - [海光 BW1100 (144GB) 2026 模型选型与实测调研台](./bw1100-144gb-2026-model-selection.html)
   - [海光 BW1100 集群 DTK 26.10 分池灰度与验收方案 (`0101`)](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md)
   - [海光 BW1100 部署 `Qwen4-35B-A3B` 最佳投产方案 (`0101`)](./0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md)
   - [海光 BW1100 部署 `Muse-Glimmer-1.5-30B` 半机黄金方案 (`0101`)](./0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md)
   - 历史基线归档：[1221A 纯 TP4](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) · [1221B DP4+EP4](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md) · [1222 线上 AB 总纲](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) · [1223 V4.1 正式部署清单](./1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md) · `var/20261223.zip`（`config.json` / `model.safetensors.index.json` / `README.md`）· `var/inferbench_warehouse.db`（`EXP-2026W51-011` / `EXP-2026W52-1221AB`）。
2. **海光官方与第三方权威来源（核验日期 `2027-01-02`）**：
   - [HYGON-AI/inference-cookbook-das: DeepSeek-V4 部署手册](https://github.com/HYGON-AI/inference-cookbook-das/blob/main/docs/model-deployment/vllm/deepseek-v4.md)（含 `DTK 26.10 vLLM DP8+EP8` 与 `V4.1` PR `#808/#834` `Engram Host Table` 规范）
   - [Artificial Analysis: DeepSeek-V4.1-Flash 综合评测 (`40.0` 智能指数)](https://artificialanalysis.ai/models/deepseek-v4-1-flash)
   - [SGLang `sglang-router` 离线 Tokenizer 120s 阻塞排查 (`sglang#29764`)](https://github.com/sgl-project/sglang/issues/29764)
