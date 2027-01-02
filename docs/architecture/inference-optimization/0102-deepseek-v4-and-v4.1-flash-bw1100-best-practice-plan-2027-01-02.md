# 海光 BW1100（8×144.0 GiB）部署 DeepSeek-V4-Flash 与 DeepSeek-V4.1-Flash 总方案与代际选型对比总纲

> **版本**：`v2.1-overview` ｜ **核验日期**：2027-01-02 ｜ **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ` 芯片代号，整机 `1,152.0 GiB` HBM3，单卡峰值 `354 TFLOPS` BF16 / `~850 TOPS` FP8·INT8，单卡显存带宽 `2.4 TB/s` / 整机 `19.2 TB/s`，双 NUMA Socket × 4 卡，机内 `HSW` 海光片间交换矩阵 `8×8 1-hop` 专用全互联；现网物理机实测配置 `256` 核 CPU / **`1,506.4 GiB`（`~1.5 TiB`）物理内存**）
> **文档定位**：本文件为 **1 总纲 + 2 独立方案**体系的概览对比总纲，聚焦两代模型底层架构差异、单机六套拓扑（`A1–A3` vs `B1–B3`）显存/THP 与三层 Roofline 性能对比、业务分池选型、非目标边界与演进决策树；**完整容器/Worker/Router/K8s 清单与 Gate-0 验收探针已分别独立成册**，请按目标模型直达对应独立方案执行。

---

## 文档体系索引（1 总纲 + 2 独立生产方案）

| 文档角色 | 文件链接 | 覆盖范围与适用对象 |
| :--- | :--- | :--- |
| **总方案（本文）** | [0102 · 双模型概览对比与集群分池决策总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) | 代际张量几何、六拓扑显存与三层 Roofline 横向对比、集群网关双池编排、六条共性 P0 红线、术语/工况速查与分阶段演进选型树（面向架构师与池化规划） |
| **独立方案 A（V4-Flash）** | [0102a · DeepSeek-V4-Flash (0731) 独立最佳投产方案](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) | `284.0B-A13B` 纯文本低幻觉编码主力：`A1 (2×TP4)` / `A2 (2×DP4+EP4)` / `A3 (1×DP8+EP8 @ DTK 26.10)` 完整显存账本、闭式 Roofline 推导、加固启动脚本（含完整 18/43 项平台算子变量）、K8s `Recreate` 与纯文本 5 合 1 Gate-0 探针 |
| **独立方案 B（V4.1-Flash）** | [0102b · DeepSeek-V4.1-Flash (1214) 独立最佳投产方案](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md) | `762.75B` 原生图文多模态与并行 Agent 旗舰：`B1 (1×TP8·DP8·EP8 W4A8+THP)` / `B3 (FP8+THP)` / `B2-Fixed (4卡容灾)`、`Engram` 侧流预取机理、加固启动脚本、K8s `Recreate`、`evalscope` 精度回归与 6 合 1 多模态/并行工具 Gate-0 探针 |

---

## 一、 双模型业务定位与终局部署总裁决对比

| 决策维度 | `DeepSeek-V4-Flash (0731)`（详见 [0102a](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md)） | `DeepSeek-V4.1-Flash (1214)`（详见 [0102b](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)） | 横向选型分水岭 |
| :--- | :--- | :--- | :--- |
| **核心能力定位** | 纯文本高确定性代码生成、IDE 补全、低幻觉仓级问答（AA 智能 `26.2` / IRT `308`，`SWE-Verified 79.0%`，`GPQA 90.8%`，**无幻觉率 `64.0%`**） | 复杂多步自主 Agent、并行工具编排与 UI/架构图视觉走查（**AA 智能 `40.0` 全场榜首**，`Terminal-Bench 4.1 56%`，`OSWorld 83.3%`，原生并行 Tool Call 提速 `40%–60%`，无幻觉率 `36.0%`） | **低幻觉纯文本编码与 IDE 实时流用 V4-Flash**；**高难度自主 Agent、多模态截图走查与并行工具链用 V4.1-Flash**（事实知识问答须挂 RAG） |
| **锁定量化权重** | **`hygon/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8`**（唯一 GPU 权重 `264.50 GiB`，零主机表卸载） | **现网在用主力（B1）**：`hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram`（几何推算 GPU `~284.93 GiB` + 主机 `2 MiB THP` `~95.3 GiB`，精确字节以现网落盘 `model.safetensors.index.json` 为准；海光实测 `HumanEval 99% / GSM8K 98%`）<br>**精度天花板（B3）**：`1214-Channel-FP8` + `THP`（实测分片精确闭合 GPU **`529.41 GiB`** + 主机 **`189.00 GiB`** = `718.41 GiB`） | `V4-Flash` 零主机内存依赖；`V4.1-Flash` 强依赖宿主机 **`2 MiB THP`**（`defrag=defer+madvise`）；现网 `~1.5 TiB` 物理机完全充裕，K8s 需将 8 卡默认 `512Gi` 容器配额上调至 `B1: 640Gi` / `B3: 896Gi–1024Gi` |
| **锁定引擎与 DTK 底座** | **现网主力（A1/A2）**：`sglang-das 0.5.18+dtk2604`（海光 DTK 26.04.1 软件栈）<br>**理论极限（A3）**：`rock-6.4.2-V2.1.0` 驱动 + `DTK 26.10`（`vLLM 0.28.1/0.33.0-dtk2610` 原生 `DP8+EP8` 入口，或待交付 `sglang-das 0.5.23+`） | **唯一生产锁死**：`sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4` 专用镜像；**按 [0101](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) §1.2 P3 策略，`V4.1` 专属节点维持 `DTK 26.04.1` 宿主机基线暂缓升级** | 严禁混用两模型镜像；全线容器必挂 `/dev/mkfd`（`hy-smi` 遥测设备）、禁挂宿主机 `/opt/dtk`（防遮蔽镜像内运行时导致 ABI 崩溃）、禁 `--privileged`、挂双 NVMe JIT 缓存卷 |
| **最优并行拓扑矩阵** | **A1 低延迟**：`2 × 纯 TP4`（整机 `8.12M KV`）<br>**A2 现网大池**：`2 × (DP4+EP4)`（整机 `27.01M KV`）<br>**A3 极限轨道**：**`1 × (DP8+EP8)` @ `DTK 26.10`**（整机 **`~57.0M KV`**） | **B1 主推生产**：**`1 × (TP8·DP8·EP8) + W4A8 + 2MiB THP`**（`mem=0.85` 净 KV **`521.76 GiB`**）<br>**B3 精度上限**：`1 × (TP8·DP8·EP8) + FP8 + 2MiB THP`（`mem=0.85` 净 KV **`288.00 GiB`**）<br>**B2-Fixed 容灾**：4 卡坏卡隔离（`chunk=8192, DISPATCH=2048, mem=0.85, b=2`） | `V4-Flash` 最小标准积木为单 NUMA `4 卡`（升 `DTK 26.10` 后可整机 8 卡合池）；`V4.1-Flash` 默认独占整机 `8 卡` |
| **投机解码与离线路由** | 显式锁 `DSPARK` 步长 `b=2`（`DP` 可寻优 `b=3`）+ 图上限 `bs=64` + 离线加固 `sglang-router`（仅 SGLang 路线配 `--dp-aware --cache-threshold 0.55`；`vLLM DP8` 走原生 DP 入口） | 显式锁 `DSPARK b=3`（高并发 `C ≥ 32` 池静态重启切 `b=2`）+ `bs_decode=64` + 离线加固 `sglang-router`（`--dp-aware --cache-threshold 0.5`） | 两代严禁回落隐式 `b=5`（静态启动参数，切档须重启）；离线 Router 必传 `--model-path`/`--tokenizer-path` + `HF_HUB_OFFLINE=1` 防 `sglang#29764`；同机 Worker 默认绑 `127.0.0.1` 防旁路管理面 |
| **被证伪与淘汰路线** | 淘汰隐式 `b=5 + bs=16 + mrr=100`（`128K C=4` 曾跌至 `4.17 tok/s`）与无亲和裸 DP 轮询 | 淘汰未卸 Engram 的 `1017-FP8 v1`（`98.60 GiB/卡` + `--disable-radix-cache` + `b=5/bs=32` 致 HBM `97.15%`）及原 `B2 (chunk=32768, mem=0.80)`（必崩 DeepEP 且双倍 THP OOM） | 经 `var/20261223.zip` 原始档案证伪对 `HSW 8×8 1-hop` `EP=8` 的误判：整机 `DP8+EP8` 在两代模型上均具备最高容量与吞吐天花板 |

### 非目标与边界（Non-Goals）

1. **不含跨机多节点 EP / RoCE / IB 互联**：本体系聚焦单机 `8 × BW1100` 机内 `HSW 8×8 1-hop` 闭环，全线锁定 `NCCL_IB_DISABLE=1`，多机扩展仅在网关/路由层水平叠加独立 8 卡节点池。
2. **不开放 `1M (1,048,576)` 满上下文窗口**：生产统一锁定 `--context-length 262144`（256K），避免图捕获 OOM 与平方级注意力延迟抖动。
3. **不含 Prefill/Decode 分离（PD Disaggregation）架构**：存量集群以单机内联混布（Chunked Prefill + RadixCache + DP-Aware Router）为基准。
4. **不含可执行 Study YAML 与离线压缩包交付**：离线脚本包、多波次压测 Study YAML 与 `InferBench` 规则适配归属下一阶段 `specs/0102a-*` 与 `specs/0102b-*` 工程交付。

---

## 二、 代际底层张量几何与 KV 架构横向对比

依据本机原始分片包 `var/20261223.zip`（`96,087` 张量 / `48` 分片 / `771,381,781,336 B = 718.41 GiB` FP8）与 `EXP-2026W51/W52` 实测台账核正两代底层几何：

| 架构维度 | `DeepSeek-V4-Flash (0731)` | `DeepSeek-V4.1-Flash (1214)` | 代际跃迁工程意义 |
| :--- | :--- | :--- | :--- |
| **骨干与层压缩机制** | `43` 层同构（`H=4096, I_moe=2048`），`CSA+HCA+mHC` + 同源 `DSpark` | **`40` 层非对称 CED**（`H=5120, I_moe=2304`，`compress_ratios` 43 项 = `2×[0]+18×[2]+20×[1]` 主干 + `3×[0]` MTP），`mHC`（`hc_mult=4`） | `V4.1` 第 `2..19` 共 `18` 层在 Prefill 执行 `2×` 压缩，使预填充与解码算力彻底解耦 |
| **路由专家与激活概率** | **`E = 256` 激活 `Top-6`**（$p = 6/256 = 2.34375\%$）+ `1` 共享专家 | **`E = 384` 激活 `Top-6`**（$p = 6/384 = 1/64 = 1.5625\%$）+ `1` 共享专家 + **3 层 MTP (`E_mtp=128 Top-3`)** | `V4.1` 专家稀疏度提升 `1.5×`，中并发（`C=16`）单步去重专家访存比例更低 |
| **总参数与激活参数** | 总参 **`284.0B`** ｜ 预填充 **`13.0B`** / 解码 **`13.0B`**（对称） | 总参 **`762.75B`**（含 `196.61B` Engram + `13.59B` MTP + `0.41B` ViT）｜ **预填充 `8.0B` / 解码 `16.0B`**（非对称） | 长文冷 Prefill 算力直降 **`-38.5%`**，而解码推理深度提升 **`+23.1%`** |
| **条件记忆表 (`Engram`)** | 无 | `layers.1 / 14`（`196.61B`）：FP8 实测含标度 **`189.00 GiB`** / INT4 推算含标度 **`~95.3 GiB`** | 确定性 `2/3/4-gram` 哈希支持 HIP 侧流 PCIe 5.0 UVA 异步预取（`layers.1` 为 1 层窗、`layers.14` 为 12 层窗；**完成 `2 MiB THP + defrag + iommu=pt + 关 ACS + Rank NUMA 亲和` 后**稳态解码残余暴露延迟目标 `< 2.0 ms`） |
| **视觉感知与工具协议** | 纯文本；`deepseek-v4` / `deepseekv4` 顺序调用 | **`32` 层 `deepseek_v41_vision`**（`max_image_tokens=1024`）；**原生并行 Tool Call**（带空格 `<｜DSML｜invoke>`） | 每张 `1080p` 图仅占 `≤ 1,024` tokens，支持多轮视觉 RadixCache 跳过 |
| **KV 压缩与双口径占用** | 全层 MLA Latent（`fp8_e4m3`）：主干 `~3,560 B/tok`；**集群实测运行时 `8.98 ~ 9.03 KiB/tok/Rank`** | `CSA2` 仅 `4` 层 `[2,8,14,20]` 写 KV + `8` 层 Indexer：**上游 FP4 口径 `~890 B/tok`**；**海光 `sglang-das` 运行时 `2.25 ~ 3.60 KiB/tok/Rank`** + `5% Free Mem` `PAGED_MQA_LOGITS` | 即使按海光最保守运行时口径（`3.60 KiB`），单 Token 综合 HBM 占用仍较 `V4-Flash` 省 **`2.51×`**（FP4 口径省 `4.0×`） |

---

## 三、 单机 `8 × 144.0 GiB` 六套拓扑显存、THP 与驻留会话横向总账

在 `--enable-dp-attention --enable-dp-lm-head`（`attn_tp = 1`）模式下，单卡物理驻留权重严格遵循统一公式：

$$W_{\text{card}}(E_{\text{ep}}) = \frac{W_{\text{routed}}}{E_{\text{ep}}} + W_{\text{non-routed}}$$

其中 `V4-Flash` 为 $258.00 / E_{\text{ep}} + 6.50\text{ GiB}$，`V4.1-Flash W4A8`（现网在用，按 `config.json` 几何推算）为 $275.00 / E_{\text{ep}} + 9.93\text{ GiB}$，`V4.1-Flash FP8+THP`（`var/20261223.zip` 精确闭合）为 $519.48 / E_{\text{ep}} + 9.93\text{ GiB}$。

> **物理机内存 vs 容器配额区分**：现网 BW1100 节点实测物理内存 **`1,506.4 GiB`（`~1.5 TiB`）**；下表同时标出通用裸机最低物理内存门槛与智算平台/K8s 单 Pod `Guaranteed QoS` 推荐内存配额（覆盖平台 4 卡 `256Gi` / 8 卡 `512Gi` 默认限额，防加载期 Page Cache + `dshm` + THP 触发容器 `cgroup OOM`）。下表“温驻留会话上限”指 KV 池按 `85%` 水位可缓存的上下文会话数，**单步活跃解码并发仍受各拓扑 `mrr` 槽位约束**。

| 横向对比维度（二进制 `1024` `GiB`，统一 `mem=0.85` 基准） | `V4` **A1** (`2×TP4`) | `V4` **A2** (`2×DP4EP4`) | `V4` **A3** (`1×DP8EP8`) | `V4.1` **B1** (`W4A8+THP`) | `V4.1` **B3** (`FP8+THP`) | `V4.1` **B2-Fixed** (`4卡容灾`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **推荐定位** | 低延迟交互 | `DTK 26.04` 现网主力 | **`DTK 26.10` 极限轨** | **8 卡默认生产主力** | **FP8 精度天花板** | 坏卡隔离降级 |
| **单卡物理权重（含非路由复制）** | `66.12 GiB` | `71.00 GiB` | **`38.75 GiB`** | **`44.31 GiB`** | **`74.87 GiB`** | `78.68 GiB` |
| **单卡净可用 KV（`mem=0.85`）** | `34.78 GiB` | `29.08 GiB` | **`~61.10 GiB`** | **`65.22 GiB`**（`0.89` 调优上限 `70.98`） | **`36.00 GiB`** | `32.84 GiB` |
| **整机有效独立 KV 总池（Token）** | `8.12M` | `27.01M` (`3.33×`) | **`~57.0M` (`7.02×`)** | **`152.0M ~ 243.2M`**（`0.89` 达 `264.6M`） | **`83.9M ~ 134.2M`** | `38.3M`/4卡 |
| **宿主机 `2 MiB THP` / 最低物理 RAM** | `0 GiB` / `256 GiB`(单4卡) | `0 GiB` / `256 GiB`(单4卡) | `0 GiB` / `512 GiB` | **`~95.3 GiB`** / `≥ 512 GiB`（推荐 `≥ 768 GiB`） | **`189.00 GiB`** / **`≥ 768 GiB`**（推荐 `≥ 1 TiB`） | `~95.3 GiB`/进程 / `≥ 512 GiB`（双进程 `≥ 768 GiB`） |
| **K8s Pod `Guaranteed` 内存配额** | `256Gi` / 半机 Pod | `256Gi` / 半机 Pod | `512Gi` / 整机 Pod | **`640Gi`** / 整机 Pod（覆盖平台默认 `512Gi`） | **`896Gi–1024Gi`** / 整机 Pod | `384Gi` / 4卡 Pod |
| **`64K` `85%` KV 池温驻留会话上限** | `105 路`（`mrr=16×2`） | `350 路`（`mrr=32×2`） | **`~739 路`** | **`≥ 1,971 路`**（`mrr=64`） | **`≥ 1,088 路`**（`mrr=64`） | `≥ 496 路`/4卡（`mrr=16`） |
| **`256K` 满窗 `85%` KV 池温驻留上限** | `26 路` | `87 路` | **`~184 路`** | **`≥ 492 路`** | **`≥ 272 路`** | `≥ 124 路`/4卡 |

---

## 四、 第一性原理三层 Roofline 性能目标与拐点规律横向对比

基于单卡 `2.4 TB/s`（有效带宽 $B_{\text{eff}} = 0.72 \times 2,235.17 = 1,609.33\text{ GiB/s}$）与 `850 TOPS` FP8/INT8 算力，按 **纯带宽物理上界（`Roofline UB`） / 显式闭式校准纯解码稳态（`Steady-State`） / 含 Prefill 摊销端到端实效（`E2E Goodput`）** 三层同台对标（闭式参数 $T_{\text{draft}}, T_{\text{tile+sync}}, T_{\text{engram,res}}, \alpha$ 详见 [0102a §四](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) 与 [0102b §四](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)）：

### 4.1 Prefill 首字延迟（`TTFT`）横向对比（区分纯算力下界与端到端目标）

| 上下文与工况 | `V4` **A1** (`2×TP4`) | `V4` **A2** (`2×DP4EP4`) | `V4` **A3** (`1×DP8EP8`) | **`V4.1` B1 (`W4A8+THP`)** | 胜出方与核心原因 |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`4K C=1` 冷（端到端 / 纯算力下界）｜热** | **实测 `0.24s`**（下界 `0.08s`）｜`0.05s` | **实测 `0.29s`**（下界 `0.09s`）｜`0.05s` | 目标 `0.22–0.26s`（下界 `0.08s`）｜`0.05s` | **目标 `0.18–0.25s`**（下界 `0.04–0.06s`）｜`0.04s` | 均处 200–300 ms 实测端到端区（含调度/分词开销），`V4.1` 算力下界最低 |
| **`64K C=1` 冷 / 热** | `3.05s / 0.49s` | `3.20–3.80s / 0.52s` | `2.80–3.30s / 0.45s` | **`1.65s / 0.28s`** | **`V4.1` 快 `~1.9×`**（`8.0B` 预填充 + 稀疏 MLA） |
| **`105K` 并发冷启**（每 4 卡 `C=8` / 整机 `C=16`） | 实测 `55.8s` | 实测 `23.7s` | 理论 `19.5–22.0s` | **理论 `14.5–18.5s`** | `DP8` 8 路并行注意力 + `8.0B` 算力最小 |
| **`256K C=1` 冷 / 热** | `35.36s / 5.34s` | `28.0–34.0s / 4.80s` | `24.0–29.0s / 4.20s` | **`8.20s / 1.30s`** | **`V4.1` 快 `3.0×–4.3×`**（抑制 $O(L^2)$ 膨胀） |
| **`1080p` UI 图 + `16K`**（首轮 / 视觉命中） | 不支持 | 不支持 | 不支持 | **`0.38–0.55s` / `0.09–0.14s`** | `V4.1` 独有 32 层 ViT + 视觉 RadixCache |

### 4.2 Decode 并发阶梯（`8 × 144.0 GiB` 整机 `Steady-State TPS / TPOT` 与 `Roofline UB`）横向对比

| 整机并发工况 | `V4` **A1** (`2×TP4`, `b=2`) | `V4` **A2** (`2×DP4EP4`, `b=2`) | `V4` **A3** (`1×DP8EP8 DTK26.10`) | **`V4.1` B1 (`1×DP8EP8 W4A8+THP`)** | 架构拐点规律 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`4K C=1`** | `UB 734` ｜ **`61.3 / 16.3ms`**（实测 `tpot 15.8–16.1ms`） | `UB 429` ｜ `49.3 / 20.3ms`（实测 `tpot 21.1–21.7ms`） | `UB 552` ｜ `57.1 / 17.5ms` | `UB 443` ｜ `50.3 / 19.9ms` (`b=3`) | **拐点 1**：`C=1` 带宽上界 `A1 > A3 > A2`；单流延迟 **`V4 A1` 最快**（无 DeepEP 锁步） |
| **`4K C=16`** | `UB 2,234` ｜ **`620.2 / 25.8ms`**（E2E `~474`） | `UB 1,959` ｜ `536.9 / 29.8ms`（加路由 E2E `~430–470`） | `UB 2,392` ｜ **`620.2 / 25.8ms`** | `UB 2,287` ｜ **`561.4 / 28.5ms`** (`b=3`) | **拐点 2**：`V4.1 B1` 凭 `384E Top-6` 稀疏度反超 `V4 A2`；`A3` 追平 `A1` |
| **`4K C=32`** | `UB 2,787` ｜ `924.9 / 34.6ms`（代码实测 E2E `~800–832`） | `UB 2,554` ｜ `829.0 / 38.6ms`（加路由 E2E `~660–740`） | `UB 3,658` ｜ **`1,006.3 / 31.8ms`** | `UB 3,625` ｜ **`1,012.7 / 31.6ms`** (`b=2`, **`5.0–5.5× v1`**) | `A1` 触及 `mrr=16×2` 队列门控，`A3` 与 `V4.1 B1` 全面超越双半机方案 |
| **`4K C=64`** | 超默认 `mrr=16×2` 上限 | `UB 3,893` ｜ `1,274.9 / 50.2ms` | `UB 6,588` ｜ **`1,616.2 / 39.6ms`** | `UB 6,075` ｜ **`1,612.1 / 39.7ms`**（B3 FP8 `~1,353 / 47.3ms`） | **拐点 3（带宽反转）**：`V4.1 B1`（`34.38 GiB/卡` 路由专家）反超 `V4 A2` **`+26.4%`** 并追平 `V4 A3`（`~1,616 tok/s`） |
| **`105K` 热解码 `C=16`** | `615.4 / 26.0ms`（原 `chunk=8192` 实测 `P95 71.62ms / HIT 64.3ms`，缩 `4096` 压入 `≤ 50ms`） | `533.3 / 30.0ms` | `617.8 / 25.9ms` | **`559.4 / 28.6ms`**（退化 **`< 0.4%`**） | `V4.1` `CSA2` 4 层 KV 令超长程解码近乎零带宽退化 |

---

## 五、 集群双池网关编排、六条共性 P0 红线与选型决策树

```mermaid
flowchart LR
    GW["企业级 AI 网关<br/>仅放行 /v1/* · X-Session-Id 一致性哈希粘性（防多副本 Router 前缀树分裂）"]
    RTR_V4["离线加固 sglang-router (V4 编码池 · 1 Active + 1 Standby)<br/>--policy cache_aware [--dp-aware] --cache-threshold 0.55<br/>--model-path LOCAL + HF_HUB_OFFLINE=1"]
    RTR_V41["离线加固 sglang-router (V4.1 旗舰池 · 8C/16G · 1 Active + 1 Standby)<br/>--policy cache_aware --dp-aware --cache-threshold 0.5<br/>--model-path LOCAL + HF_HUB_OFFLINE=1"]

    subgraph P_V4["V4-Flash (0731) 编码算力池（详见 0102a）"]
      V4_A1["A1: 2×纯 TP4（低延迟 IDE 补全 · Worker 127.0.0.1）"]
      V4_A2["A2: 2×(DP4+EP4)（DTK 26.04 大池 · Worker 127.0.0.1）"]
      V4_A3["A3: 1×(DP8+EP8)（DTK 26.10 极限池 · vLLM 原生 DP 或 sglang 0.5.23+）"]
    end

    subgraph P_V41["V4.1-Flash (1214) 旗舰 Agent 池（详见 0102b）"]
      V41_B1["B1: 1×(TP8·DP8·EP8) W4A8+THP（默认主力 · mem=0.85）"]
      V41_B3["B3: 1×(TP8·DP8·EP8) FP8+THP（精度上限 · Pod 896Gi）"]
      V41_B2["B2-Fixed: 4 卡坏卡降级容灾（chunk=8192 + GPU/NUMA 隔离）"]
    end

    GW -- "纯文本低幻觉编码 / IDE 实时流" --> RTR_V4 --> P_V4
    GW -- "多模态走查 / 并行 Agent / 复杂推理" --> RTR_V41 --> P_V41
```

> **安全与高可用硬约束**：单机同宿主机前置 `sglang-router` 时，所有 Worker 默认绑定 `WORKER_HOST=127.0.0.1`（彻底阻断集群内旁路直调 `/flush_cache`、`/get_server_info`）；跨机 K8s Pod 部署时配 `NetworkPolicy` 仅放行 Router/监控来源，且双机合池推荐 `1 Active + 1 Standby`（若双活 `replicas: 2`，外层网关必须按 `X-Session-Id` 做一致性哈希防前缀树分裂）。

### 5.1 双模型共性六条 P0 一票否决生死红线

| 编号 | 监控维度 | P0 一票否决红线（越线即回滚或切流） |
| :---: | :--- | :--- |
| **P0-1** | 单卡 HBM 显存峰值（`/opt/hyhal/bin/hy-smi`） | **`> 92.0%`** 或宿主机/容器新增 `cgroup OOM` |
| **P0-2** | 长程热解码尾延迟（`S2b 105K TPOT P95`） | **`> 50.0 ms`**（高混批 `07_prefix_r90 > 70.0 ms`） |
| **P0-3** | DP 各 Rank 投机接受率极差（`avg_spec_accept_length`） | **`> 0.80`**（绿区 `≤ 0.40`） |
| **P0-4** | 请求回退重算与非偶发错误率 | `num_retracted_reqs` 增量 **`> 2`** 或错误率 **`> 0.5%`** |
| **P0-5** | 热前缀缓存命中率 / 离线 Router 延迟 | 命中率 **`< 75.0%`**（绿区 `≥ 85%`）或转发延迟 `≥ 2.0 ms` |
| **P0-6** | 内容完整性与输出保真（Gate-0 / `builtin-500-v1` / `evalscope`） | `</think>` / `<｜DSML｜` 泄漏、`U+FFFD`、空正文或 `sgl-project/sglang#34189` 并发标识符篡改 **`> 0`**；智力回退 **`> 2.0 pp`** |

### 5.2 分池选型与演进决策清单

1. **按业务流量分流**：
   - 纯文本代码补全、确定性单测生成、要求高事实无幻觉率（`64.0%`）→ **路由至 `V4-Flash` 池**（见 [0102a](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md)）；
   - 复杂跨仓库重构 Agent、终端多步排障、需原生并行 Tool Calling 或 UI 截图/架构图理解 → **路由至 `V4.1-Flash` 池**（见 [0102b](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)）。
2. **按宿主机驱动与容器内存配额演进**：
   - **存量 `DTK 26.04.1` 节点（现网实测 `~1.5 TiB` 物理机）**：`V4-Flash` 运行 **A1 / A2**（半机 Pod `256Gi`）；`V4.1-Flash` 专属节点按 [0101](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) §1.2 **P3 策略维持 `DTK 26.04.1` 基线暂缓升级**，运行 **B1 (`W4A8 + 2 MiB THP`)**（K8s Pod 内存配额由平台默认 `512Gi` 调至 **`640Gi Guaranteed`**）；
   - **启用 FP8 精度天花板（B3）**：宿主机满足 `RAM ≥ 768 GiB`（现网 `~1.5 TiB` 满足）、K8s Pod 配额调至 **`896Gi–1024Gi Guaranteed`**，并离峰完成 `iommu=pt` + 关 49 桥 `ACS` + `THP defrag=defer+madvise`，即可为 `V4.1-Flash` 启用 **B3 (`1214-Channel-FP8 + 2 MiB THP`)**；
   - **升级 `rock-6.4.2-V2.1.0` + `DTK 26.10`（通过 `S0Auditor` `driver_audit.dtk2610_ready == True`）节点**：`V4-Flash` 切入 **A3 (`1×DP8+EP8`)** 释放 `~57.0M KV` 与 `1,616 tok/s` 整机极限；`V4.1-Flash` 专属节点暂不随 `A3` 盲目升级（若确需在升级节点临时混跑 `sf_b075-dpskv4`，须前置通过专项 S0 + Gate-0 + `hipHostRegister` THP 兼容验收）。

---

## 六、 术语、压测场景与缺陷编号速查表

| 类别 | 标识符 | 简明工程定义 |
| :--- | :--- | :--- |
| **海光硬件与栈** | `NMZ` / `HSW` / `DTK` / `HCU` / `/dev/mkfd` | `NMZ` 为 BW1100 芯片架构代号（`gfx938`）；`HSW` 为海光片间 8×8 1-hop 交换矩阵；`DTK` 为海光深算工具套件；`HCU` 为海光异构算子后端；`/dev/mkfd` 为管理/遥测字符设备（缺挂致 `hy-smi` 报 `Open mkfd failed`）；严禁挂宿主机 `/opt/dtk` 以免覆盖容器内 DTK 运行时引发 ABI 崩溃 |
| **算子与模型架构** | `AITER` / `LightOp` / `CSA2` / `CED` / `mHC` / `DSML` | `AITER` 为 AMD/ROCm 融合算子库（与 `V4.1` W4A8 冲突必须置 `0`）；`LightOp` 为海光自研融合算子集；`CSA2` 为 V4.1 仅 4 层写 KV 的压缩稀疏注意力；`CED` 为 Prefill 2× 编码-解码非对称压缩；`mHC` 为多路超连接残差；`DSML` 为 DeepSeek 标记语言（V4.1 并行工具标签 `<｜DSML｜invoke>` 含空格，须专用解析器防泄漏） |
| **压测场景代号** | `S2b` / `S2c` / `S2d` / `07_prefix_r90` (`r90`) | `S2b`：`64K→105K` 长程编码热主场景（单 4 卡 `C=8` / 整机 `C=16`，20 轮，验收 `TPOT P95 ≤ 50 ms`）；`S2c`：`4.5M–6.0M tok` 工作集 KV 墙抗驱逐场；`S2d`：8–16 路共享 `6K` System Prompt 热点均衡场；`07_prefix_r90`（简称 `r90`）：`90%` 共享前缀高混批压测 |
| **质量与审计工具** | `S0Auditor` / `QualityScorer v2.1` / `builtin-500-v1` / `General60` | 均为 `InferBench` 内置验收组件：`S0Auditor` 核验宿主机驱动/`mkfd`/`driver_audit.dtk2610_ready`；`QualityScorer v2.1` 检测 `</think>`/`U+FFFD`/空正文；`builtin-500-v1` 与 `General60` 为内置 500 题与 60 题防降智评测集 |
| **历史缺陷编号** | `sgl-project/sglang#33614` · `#34189` · `HYGON-AI/sglang-das#721` | `#33614`：SGLang `0.5.18` 纯 `TP4` 开 DSpark 偶发跨卡采样乱码/挂死；`#34189`：DSPARK 并发异构长短标识符单字符篡改；`#721`：具名 `tool_choice` 结果落入正文 |

---

## 七、 关联资产与权威证据索引

- **本系列独立部署方案**：[0102a · DeepSeek-V4-Flash (0731) 独立方案](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) · [0102b · DeepSeek-V4.1-Flash (1214) 独立方案](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)
- **同底座关联方案**：[DTK 26.10 分池升级方案 (`0101`)](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) · [Qwen4-35B-A3B 最佳实践 (`0101`)](./0101-qwen4-35b-a3b-bw1100-144gb-best-practice-plan-2027-01-01.md) · [Muse-Glimmer-1.5-30B 半机方案 (`0101`)](./0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md)
- **上游权威来源（核验日期 `2027-01-02`）**：[HYGON-AI/inference-cookbook-das: DeepSeek-V4 部署手册](https://github.com/HYGON-AI/inference-cookbook-das/blob/main/docs/model-deployment/vllm/deepseek-v4.md) · [Artificial Analysis: DeepSeek-V4.1-Flash](https://artificialanalysis.ai/models/deepseek-v4-1-flash) · [`sglang-router` 离线 120s 阻塞排查 (`sglang#29764`)](https://github.com/sgl-project/sglang/issues/29764)
