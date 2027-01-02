# 海光 BW1100（8×144.0 GiB）部署 DeepSeek-V4-Flash 与 DeepSeek-V4.1-Flash 总方案与代际选型对比总纲

> **版本**：`v2.0-overview` ｜ **核验日期**：2027-01-02 ｜ **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ`，整机 `1,152.0 GiB` HBM3，单卡峰值 `354 TFLOPS` BF16 / `~850 TOPS` FP8·INT8，单卡显存带宽 `2.4 TB/s` / 整机 `19.2 TB/s`，双 NUMA Socket × 4 卡，机内 `HSW` 8×8 1-hop 专用全互联）
> **文档定位**：本文件为 **1 总纲 + 2 独立方案**体系的概览对比总纲，聚焦两代模型底层架构差异、单机六套拓扑（`A1–A3` vs `B1–B3`）显存/THP 与三层 Roofline 性能对比、业务分池选型与演进决策树；**完整容器/Worker/Router/K8s 清单与 Gate-0 验收探针已分别独立成册**，请按目标模型直达对应独立方案执行。

---

## 文档体系索引（1 总纲 + 2 独立生产方案）

| 文档角色 | 文件链接 | 覆盖范围与适用对象 |
| :--- | :--- | :--- |
| **总方案（本文）** | [0102 · 双模型概览对比与集群分池决策总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) | 代际张量几何、六拓扑显存与三层 Roofline 横向对比、集群网关双池编排、六条共性 P0 红线与分阶段演进选型树（面向架构师与池化规划） |
| **独立方案 A（V4-Flash）** | [0102a · DeepSeek-V4-Flash (0731) 独立最佳投产方案](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) | `284.0B-A13B` 纯文本低幻觉编码主力：`A1 (2×TP4)` / `A2 (2×DP4+EP4)` / `A3 (1×DP8+EP8 @ DTK 26.10)` 完整显存账本、Roofline 推导、加固启动脚本、K8s `Recreate` 与纯文本 5 合 1 Gate-0 探针 |
| **独立方案 B（V4.1-Flash）** | [0102b · DeepSeek-V4.1-Flash (1214) 独立最佳投产方案](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md) | `762.75B` 原生图文多模态与并行 Agent 旗舰：`B1 (1×TP8·DP8·EP8 W4A8+THP)` / `B3 (FP8+THP)` / `B2-Fixed (4卡容灾)`、`Engram` 侧流预取机理、加固启动脚本、K8s `Recreate` 与 6 合 1 多模态/并行工具 Gate-0 探针 |

---

## 一、 双模型业务定位与终局部署总裁决对比

| 决策维度 | `DeepSeek-V4-Flash (0731)`（详见 [0102a](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md)） | `DeepSeek-V4.1-Flash (1214)`（详见 [0102b](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)） | 横向选型分水岭 |
| :--- | :--- | :--- | :--- |
| **核心能力定位** | 纯文本高确定性代码生成、IDE 补全、低幻觉仓级问答（AA 智能 `26.2`，`SWE-Verified 79.0%`，`GPQA 90.8%`，**无幻觉率 `64.0%`**） | 复杂多步自主 Agent、并行工具编排与 UI/架构图视觉走查（**AA 智能 `40.0` 全场榜首**，`TB 4.1 56%`，`OSWorld 83.3%`，原生并行 Tool Call 提速 `40%–60%`，无幻觉率 `36.0%`） | **低幻觉纯文本编码与 IDE 实时流用 V4-Flash**；**高难度自主 Agent、多模态截图走查与并行工具链用 V4.1-Flash**（知识问答须挂 RAG） |
| **锁定量化权重** | **`hygon/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8`**（唯一 GPU 权重 `264.50 GiB`，零主机表卸载） | **生产主力（B1）**：`hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram`（唯一 GPU 权重 `284.99 GiB` + 主机 `2 MiB THP` `~95.3 GiB`；海光实测 `HumanEval 99% / GSM8K 98%`）<br>**精度天花板（B3）**：`1214-Channel-FP8` + `THP`（GPU `534.05 GiB` + 主机 `~189.0 GiB`） | `V4-Flash` 零主机内存依赖；`V4.1-Flash` 强依赖宿主机 **`2 MiB THP`** 与 `RAM ≥ 512 GiB`（B3 要求 `≥ 768 GiB`） |
| **锁定引擎与 DTK 底座** | **现网主力（A1/A2）**：`sglang-das 0.5.18+dtk2604`<br>**理论极限（A3）**：`rock-6.4.2-V2.1.0` + `DTK 26.10`（`vLLM 0.28.1/0.33.0-dtk2610` `DP8+EP8` 或 `sglang-das 0.5.23+`） | **唯一生产锁死**：`sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4` 专用镜像（宿主机升至 `rock-6.4.2-V2.1.0` 后经 `/opt/hyhal` 向下兼容） | 严禁混用两模型镜像；全线容器统一挂 `/dev/mkfd`、禁挂宿主机 `/opt/dtk`、移除 `--privileged`、挂 NVMe JIT 缓存卷 |
| **最优并行拓扑矩阵** | **A1 低延迟**：`2 × 纯 TP4`（整机 `8.12M KV`）<br>**A2 现网大池**：`2 × (DP4+EP4)`（整机 `27.01M KV`）<br>**A3 极限轨道**：**`1 × (DP8+EP8)` @ `DTK 26.10`**（整机 **`~57.0M KV`**） | **B1 主推生产**：**`1 × (TP8·DP8·EP8) + W4A8 + 2MiB THP`**（净 KV `529.6–572.5 GiB`）<br>**B3 精度上限**：`1 × (TP8·DP8·EP8) + FP8 + 2MiB THP`（净 KV `~298.6 GiB`）<br>**B2-Fixed 容灾**：4 卡坏卡隔离（`chunk=8192, DISPATCH=2048, mem=0.85, b=2`） | `V4-Flash` 最小标准积木为单 NUMA `4 卡`（升 `DTK 26.10` 后可整机 8 卡合池）；`V4.1-Flash` 默认独占整机 `8 卡` |
| **投机解码与离线路由** | 显式锁 `DSPARK b=2`（`DP` 可寻优 `b=3`）+ `bs=64` + 离线加固 `sglang-router`（`DP` 必带 `--dp-aware --cache-threshold 0.55`） | 显式锁 `DSPARK b=3`（`C ≥ 32` 收敛 `b=2`）+ `bs_decode=64` + 离线加固 `sglang-router`（`--dp-aware --cache-threshold 0.5`） | 两代均严禁回落隐式 `b=5`，且离线 Router 均必传 `--model-path`/`--tokenizer-path` + `HF_HUB_OFFLINE=1` 防 `sglang#29764` |
| **被证伪与淘汰路线** | 淘汰隐式 `b=5 + bs=16 + mrr=100`（`128K C=4` 曾跌至 `4.17 tok/s`）与无亲和裸 DP 轮询 | 淘汰未卸 Engram 的 `v1`（`98.60 GiB/卡` + `--disable-radix-cache` + `b=5/bs=32` 致 HBM `97.15%`）及原 `B2 (chunk=32768, mem=0.80)`（必崩 DeepEP 且双倍 THP OOM） | 经 `var/20261223.zip` 原始档案证伪对 `HSW 8×8 1-hop` `EP=8` 的误判：整机 `DP8+EP8` 在两代模型上均具备最高容量与吞吐天花板 |

---

## 二、 代际底层张量几何与 KV 架构横向对比

依据本机原始分片包 `var/20261223.zip`（`96,087` 张量 / `48` 分片 / `718.41 GiB` FP8）与 `EXP-2026W51/W52` 实测台账核正两代底层几何：

| 架构维度 | `DeepSeek-V4-Flash (0731)` | `DeepSeek-V4.1-Flash (1214)` | 代际跃迁工程意义 |
| :--- | :--- | :--- | :--- |
| **骨干与层压缩机制** | `43` 层同构（`H=4096, I_moe=2048`），`CSA+HCA+mHC` + 同源 `DSpark` | **`40` 层非对称 CED**（`H=5120, I_moe=2304`，`compress_ratios` 43 项 = `2×[0]+18×[2]+20×[1]` 主干 + `3×[0]` MTP），`mHC`（`hc_mult=4`） | `V4.1` 第 `2..19` 共 `18` 层在 Prefill 执行 `2×` 压缩，使预填充与解码算力彻底解耦 |
| **路由专家与激活概率** | **`E = 256` 激活 `Top-6`**（$p = 6/256 = 2.34375\%$）+ `1` 共享专家 | **`E = 384` 激活 `Top-6`**（$p = 6/384 = 1/64 = 1.5625\%$）+ `1` 共享专家 + **3 层 MTP (`E_mtp=128 Top-3`)** | `V4.1` 专家稀疏度提升 `1.5×`，中并发（`C=16`）单步去重专家访存比例更低 |
| **总参数与激活参数** | 总参 **`284.0B`** ｜ 预填充 **`13.0B`** / 解码 **`13.0B`**（对称） | 总参 **`762.75B`**（含 `196.61B` Engram + `13.59B` MTP + `0.41B` ViT）｜ **预填充 `8.0B` / 解码 `16.0B`**（非对称） | 长文冷 Prefill 算力直降 **`-38.5%`**，而解码推理深度提升 **`+23.1%`** |
| **条件记忆表 (`Engram`)** | 无 | `layers.1 / 14`（`196.61B`）：FP8 含标度 `~189.0 GiB` / INT4 含标度 `~95.3 GiB` | 确定性 `2/3/4-gram` 哈希支持 HIP 侧流经 PCIe 5.0 UVA 异步预取，残余暴露延迟 **`< 2.0 ms`** |
| **视觉感知与工具协议** | 纯文本；`deepseek-v4` / `deepseekv4` 顺序调用 | **`32` 层 `deepseek_v41_vision`**（`max_image_tokens=1024`）；**原生并行 Tool Call**（带空格 `<｜DSML｜invoke>`） | 每张 `1080p` 图仅占 `≤1,024` tokens，支持多轮视觉 RadixCache 跳过 |
| **KV 压缩与双口径占用** | 全层 MLA Latent（`fp8_e4m3`）：主干 `~3,560 B/tok`；**集群实测运行时 `8.98 ~ 9.03 KiB/tok/Rank`** | `CSA2` 仅 `4` 层 `[2,8,14,20]` 写 KV + `8` 层 Indexer：**上游 FP4 口径 `~890 B/tok`**；**海光 `sglang-das` 运行时 `2.25 ~ 3.60 KiB/tok/Rank`** + `5% PAGED_MQA_LOGITS` | 即使按海光最保守运行时口径（`3.60 KiB`），单 Token 综合 HBM 占用仍较 `V4-Flash` 省 **`2.51×`**（FP4 口径省 `4.0×`） |

---

## 三、 单机 `8 × 144.0 GiB` 六套拓扑显存、THP 与驻留并发横向总账

在 `--enable-dp-attention --enable-dp-lm-head`（`attn_tp = 1`）模式下，单卡物理驻留权重严格遵循统一公式：

$$W_{\text{card}}(E_{\text{ep}}) = \frac{W_{\text{routed}}}{E_{\text{ep}}} + W_{\text{non-routed}}$$

其中 `V4-Flash` 为 $258.00 / E_{\text{ep}} + 6.50\text{ GiB}$，`V4.1-Flash W4A8` 为 $275.02 / E_{\text{ep}} + 9.97\text{ GiB}$，`V4.1-Flash FP8+THP` 为 $524.08 / E_{\text{ep}} + 9.97\text{ GiB}$：

| 横向对比维度（二进制 `1024` `GiB`） | `V4` **A1** (`2×TP4`) | `V4` **A2** (`2×DP4EP4`) | `V4` **A3** (`1×DP8EP8`) | `V4.1` **B1** (`W4A8+THP`) | `V4.1` **B3** (`FP8+THP`) | `V4.1` **B2-Fixed** (`4卡容灾`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **推荐定位** | 低延迟交互 | `DTK 26.04` 现网主力 | **`DTK 26.10` 极限轨** | **8 卡默认生产主力** | **FP8 精度天花板** | 坏卡隔离降级 |
| **单卡物理权重（含非路由复制）** | `66.12 GiB` | `71.00 GiB` | **`38.75 GiB`** | **`44.35 GiB`** | `75.48 GiB` | `78.72 GiB` |
| **单卡净可用 KV（`mem=0.85..0.89`）** | `34.78 GiB` | `29.08 GiB` | **`~61.10 GiB`** | **`66.20 ~ 71.56 GiB`** | `~37.32 GiB` | `~31.50 GiB` |
| **整机有效独立 KV 总池（Token）** | `8.12M` | `27.01M` (`3.33×`) | **`~57.0M` (`7.02×`)** | **`154M ~ 266M`**（保守） | **`86.9M ~ 139.1M`** | `~36.7M`/4卡 |
| **宿主机 `2 MiB THP` / 最低 RAM** | `0 GiB` / `256 GiB` | `0 GiB` / `256 GiB` | `0 GiB` / `512 GiB` | **`~95.3 GiB`** / `512 GiB` | **`~189.0 GiB`** / **`768 GiB`** | `~95.3 GiB`/进程 |
| **`64K` `85%` 安全驻留并发路数** | `105 路` | `350 路` | **`~739 路`** | **`≥ 1,997 路`** | **`≥ 1,125 路`** | `~475 路`/4卡 |
| **`256K` 满窗 `85%` 安全驻留路数** | `26 路` | `87 路` | **`~184 路`** | **`≥ 499 路`** | **`≥ 281 路`** | `~118 路`/4卡 |

---

## 四、 第一性原理三层 Roofline 性能目标与拐点规律横向对比

基于单卡 `2.4 TB/s`（$\eta_{\text{BW}} \approx 0.72$）与 `850 TOPS` FP8/INT8 算力，按 **纯带宽物理上界（`Roofline UB`） / 第一性原理校准纯解码稳态（`Steady-State`） / 含 Prefill 摊销端到端实效（`E2E Goodput`）** 三层同台对标（详细推导方程见 [0102a §四](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) 与 [0102b §四](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)）：

### 4.1 Prefill 首字延迟（`TTFT`）横向对比

| 上下文与工况 | `V4` **A1** (`2×TP4`) | `V4` **A2** (`2×DP4EP4`) | `V4` **A3** (`1×DP8EP8`) | **`V4.1` B1 (`W4A8+THP`)** | 胜出方与核心原因 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`4K C=1` 冷 / 热** | `0.08s / 0.05s` | `0.09s / 0.05s` | `0.08s / 0.05s` | **`0.04–0.06s / 0.04s`** | 均亚百毫秒，`V4.1` 略快 |
| **`64K C=1` 冷 / 热** | `3.05s / 0.49s` | `3.20–3.80s / 0.52s` | `2.80–3.30s / 0.45s` | **`1.65s / 0.28s`** | **`V4.1` 快 `~1.9×`**（`8.0B` 预填充 + 稀疏 MLA） |
| **`105K` 并发冷启**（单半机 `C=8` / 整机 `C=16`） | 实测 `55.8s` | 实测 `23.7s` | 理论 `19.5–22.0s` | **理论 `14.5–18.5s`** | `DP8` 8 路并行注意力 + `8.0B` 算力最小 |
| **`256K C=1` 冷 / 热** | `35.36s / 5.34s` | `28.0–34.0s / 4.80s` | `24.0–29.0s / 4.20s` | **`8.20s / 1.30s`** | **`V4.1` 快 `3.0×–4.3×`**（抑制 $O(L^2)$ 膨胀） |
| **`1080p` UI 图 + `16K`**（首轮 / 视觉命中） | 不支持 | 不支持 | 不支持 | **`0.38–0.55s` / `0.09–0.14s`** | `V4.1` 独有 32 层 ViT + 视觉 RadixCache |

### 4.2 Decode 并发阶梯（`8 × 144.0 GiB` 整机 `Steady-State TPS / TPOT` 与 `Roofline UB`）横向对比

| 整机并发工况 | `V4` **A1** (`2×TP4`, `b=2`) | `V4` **A2** (`2×DP4EP4`, `b=2`) | `V4` **A3** (`1×DP8EP8 DTK26.10`) | **`V4.1` B1 (`1×DP8EP8 W4A8+THP`)** | 架构拐点规律 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`4K C=1`** | `UB 349` ｜ **`56.5 / 17.7ms`**（实测 `56.8`） | `UB 365` ｜ `46.0 / 21.7ms` | `UB 376` ｜ `47.8 / 20.9ms` | `UB 393` ｜ `46.6 / 21.5ms` (`b=3`) | **拐点 1**：单流极致延迟 **`V4 A1` 最快**（无 DeepEP 锁步） |
| **`4K C=16`** | `UB 1,690` ｜ **`654.8 / 24.4ms`**（E2E `~474`） | `UB 1,980` ｜ `567.0 / 28.2ms` | `UB 2,490` ｜ `614.5 / 26.0ms` | `UB 2,364` ｜ **`585.9 / 27.3ms`** (`b=3`) | **拐点 2**：`V4.1` 凭 `384E Top-6` 稀疏度反超 `V4 A2` |
| **`4K C=32`** | `UB 2,390` ｜ **`1,080.5 / 29.6ms`**（E2E `~832`） | `UB 2,870` ｜ `967.3 / 33.1ms` | `UB 3,920` ｜ **`1,075.1 / 29.8ms`** | `UB 3,400` ｜ **`938.5 / 34.1ms`** (`b=2`, **`5.1–6.0× v1`**) | `A1` 触及 `mrr=32` 队列门控，`A3` 追平 `A1` 且 KV 达 `7.02×` |
| **`4K C=64`** | 超默认 `mrr=32` 上限 | `UB 3,850` ｜ `1,643.2 / 38.9ms` | `UB 5,680` ｜ **`1,912.3 / 33.5ms`** | `UB 5,824` ｜ **`1,631.8 / 39.2ms`**（B3 FP8 `~1,495`） | **拐点 3（带宽反转）**：`V4.1 B1`（`34.38 GiB/卡` 路由专家）追平 `V4 A2`（`64.50 GiB/卡`）；`V4 A3` 登顶 `1,912 tok/s` |
| **`105K` 热解码 `C=16`** | `646.2 / 24.8ms`（实测热 `P95 65.2ms`） | `562.8 / 28.4ms` | `610.2 / 26.2ms` | **`583.4 / 27.4ms`**（退化 **`<0.5%`**） | `V4.1` `CSA2` 4 层 KV 令超长程解码近乎零带宽退化 |

---

## 五、 集群双池网关编排、六条共性 P0 红线与选型决策树

```mermaid
flowchart LR
    GW["企业级 AI 网关<br/>仅放行 /v1/* · X-Session-Id 一致性哈希粘性"]
    RTR_V4["离线加固 sglang-router (V4 编码池)<br/>--policy cache_aware [--dp-aware] --cache-threshold 0.55<br/>--model-path LOCAL + HF_HUB_OFFLINE=1"]
    RTR_V41["离线加固 sglang-router (V4.1 旗舰池)<br/>--policy cache_aware --dp-aware --cache-threshold 0.5<br/>--model-path LOCAL + HF_HUB_OFFLINE=1"]

    subgraph P_V4["V4-Flash (0731) 编码算力池（详见 0102a）"]
      V4_A1["A1: 2×纯 TP4（低延迟 IDE 补全）"]
      V4_A2["A2: 2×(DP4+EP4)（DTK 26.04 大池）"]
      V4_A3["A3: 1×(DP8+EP8)（DTK 26.10 极限池）"]
    end

    subgraph P_V41["V4.1-Flash (1214) 旗舰 Agent 池（详见 0102b）"]
      V41_B1["B1: 1×(TP8·DP8·EP8) W4A8+THP（默认主力）"]
      V41_B3["B3: 1×(TP8·DP8·EP8) FP8+THP（768GiB 精度上限）"]
      V41_B2["B2-Fixed: 4 卡坏卡降级容灾（chunk=8192）"]
    end

    GW -- "纯文本低幻觉编码 / IDE 实时流" --> RTR_V4 --> P_V4
    GW -- "多模态走查 / 并行 Agent / 复杂推理" --> RTR_V41 --> P_V41
```

### 5.1 双模型共性六条 P0 一票否决生死红线

| 编号 | 监控维度 | P0 一票否决红线（越线即回滚或切流） |
| :---: | :--- | :--- |
| **P0-1** | 单卡 HBM 显存峰值（`/opt/hyhal/bin/hy-smi`） | **`> 92.0%`** 或宿主机新增 `cgroup OOM` |
| **P0-2** | 长程热解码尾延迟（`S2b 105K TPOT P95`） | **`> 50.0 ms`**（高混批 `r90 > 70.0 ms`） |
| **P0-3** | DP 各 Rank 投机接受率极差（`avg_spec_accept_length`） | **`> 0.80`**（绿区 `≤ 0.40`） |
| **P0-4** | 请求回退重算与非偶发错误率 | `num_retracted_reqs` 增量 **`> 2`** 或错误率 `> 0.5%` |
| **P0-5** | 热前缀缓存命中率 / 离线 Router 延迟 | 命中率 **`< 75.0%`**（绿区 `≥ 85%`）或转发延迟 `≥ 2.0 ms` |
| **P0-6** | 内容完整性与输出保真（Gate-0 / `builtin-500-v1`） | `</think>` / `<｜DSML｜` 泄漏、`U+FFFD`、空正文或 `#34189` 篡改 **`> 0`**；智力回退 `> 2.0 pp` |

### 5.2 分池选型与演进决策清单

1. **按业务流量分流**：
   - 纯文本代码补全、确定性单测生成、要求高事实无幻觉率（`64.0%`）→ **路由至 `V4-Flash` 池**（见 [0102a](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md)）；
   - 复杂跨仓库重构 Agent、终端多步排障、需原生并行 Tool Calling 或 UI 截图/架构图理解 → **路由至 `V4.1-Flash` 池**（见 [0102b](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)）。
2. **按宿主机硬件与 DTK 版本演进**：
   - **存量 `DTK 26.04.1` + `512 GiB RAM` 节点**：`V4-Flash` 运行 **A1 / A2**；`V4.1-Flash` 运行 **B1 (`W4A8 + 2 MiB THP`)**；
   - **扩容 `768 GiB RAM` + 离峰开启 `iommu=pt` & 关闭 49 桥 `ACS` 节点**：可为 `V4.1-Flash` 启用 **B3 (`1214-Channel-FP8 + 2 MiB THP`)** 释放原生 FP8 精度天花板；
   - **升级 `rock-6.4.2-V2.1.0` + `DTK 26.10`（通过 `S0Auditor` `dtk2610_ready == True`）节点**：`V4-Flash` 切入 **A3 (`1×DP8+EP8`)** 释放 `~57.0M KV` 与 `1,912 tok/s` 整机极限；`V4.1-Flash` 继续经宿主机 `/opt/hyhal` 兼容层锁定 `sf_b075-dpskv4` 专用镜像平稳运行。

---

## 六、 关联资产与权威证据索引

- **本系列独立部署方案**：[0102a · DeepSeek-V4-Flash (0731) 独立方案](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) · [0102b · DeepSeek-V4.1-Flash (1214) 独立方案](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)
- **同底座关联方案与选型台**：[海光 BW1100 (144GB) 2026 模型选型与实测调研台](./bw1100-144gb-2026-model-selection.html) · [DTK 26.10 分池升级方案 (`0101`)](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) · [Qwen4-35B-A3B 最佳实践 (`0101`)](./0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md) · [Muse-Glimmer-1.5-30B 半机方案 (`0101`)](./0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md)
- **上游权威来源（核验日期 `2027-01-02`）**：[HYGON-AI/inference-cookbook-das: DeepSeek-V4 部署手册](https://github.com/HYGON-AI/inference-cookbook-das/blob/main/docs/model-deployment/vllm/deepseek-v4.md) · [Artificial Analysis: DeepSeek-V4.1-Flash](https://artificialanalysis.ai/models/deepseek-v4-1-flash) · [`sglang-router` 离线 120s 阻塞排查 (`sglang#29764`)](https://github.com/sgl-project/sglang/issues/29764)
