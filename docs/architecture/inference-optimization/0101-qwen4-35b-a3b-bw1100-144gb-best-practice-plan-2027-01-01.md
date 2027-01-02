# 海光 BW1100（8×144GB）部署 Qwen4-35B-A3B（多模态 + PLE 驻显存 + ReplaySSM MTP）半机黄金架构与双臂 A/B 验收完整方案

> **版本**：`v2.0-production-hardened` ｜ **日期**：2027-01-01 ｜ **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ`，整机 `1,152.0 GiB`，峰值 `354 TFLOPS` BF16 / `~850 TOPS` INT8，带宽 `2.4 TB/s`，双 NUMA Socket × 4 卡，机内 `HSW` 8×8 1-hop 专用全互联）
> **目标模态**：全量多模态默认常驻（文本 / 代码 / UI 截图 / 架构图 / 视频帧，内置原生视觉编码塔 + `--mm-processor-cache-gb 4`；纯文本/代码专池可按需切 `--language-model-only`）
> **锁定引擎与底座栈**：海光 DCU `vLLM 0.33.0-ubuntu22.04-dtk2610-py3.12`（或集成 `HYGON-AI/vllm-plugin-das 0.36.0` 的 `DTK 26.10` 镜像，宿主机内核驱动 `rock-6.4.2-V2.1.0+`，通过 `S0Auditor` `dtk2610_ready == True` 门禁）+ 顶层离线加固版 `sglang-router (--policy cache_aware --cache-threshold 0.55)`
> **锁定唯一权重**：`hygon/Qwen4-35B-A3B-channel-w8a8-slimquant`（`SlimQuant INT8 W8A8`，`AITER` MoE + `BoltOPs` QSA + `FLASH_ATTN`）
> **锁定唯一拓扑**：双半机黄金单元合流 **`4 × (TP=2 + EP=2)`**（单半机 = `1 颗 NUMA Socket · 4 卡 = 2 × (TP=2 + EP=2)`）+ **`--engram-config '{"cpu_offload":false}'`（20.48B PLE 静态表常驻 144GB HBM3）** + **`--use-replayssm` 内置 MTP**

---

## 执行摘要：终局架构裁决（一表钉死）

针对现网真实生产流量特征（24 小时 `~275M Prompt : ~4.1M Gen ≈ 66:1` 重预填充比例、`83.4%` 前缀缓存命中率、日均活跃并发 `22.9`、上下文 `64K–256K` 及多轮 UI 截图视觉编程需求）与宿主机客观约束（历史累计 `67` 次容器 `cgroup OOM`、离峰维护前 49 个 PCIe 桥仍处于 `ACS+` 且未配 `iommu=pt`），对照集群 `Muse-Glimmer-1.5-30B` 半机黄金标准与 `DTK 26.10` 升级规范，经引擎栈、量化精度、并行几何与 Roofline 带宽交叉淘汰推演，**唯一锁定最佳投产与调优演进方案**如下：

| 决策维度 | 唯一锁定配置 | 核心定量依据与被淘汰路线证伪 |
| :--- | :--- | :--- |
| **推理引擎与路由层** | **HCU `vLLM 0.33.0+ / vllm-plugin-das 0.36.0`**（`DTK 26.10`）+ 离线加固 **`sglang-router (cache_aware 0.55)`** | 淘汰通用开源 `sglang-das` 作为 `256K + 多模态` 主生产栈：① 海光 Cookbook `PR #816` 尚未合入，上游主线存在混批 `QSA prefix_lens % 4 == 0` 断言崩溃（`sglang#55772`）；② ROCm 同族（MI300X）96 组实测 `vLLM 0.36 (AITER)` 在 `4K/512 c=64` 吞吐胜 SGLang **`+85.7%`**（`2,713.6` vs `1,461.2 tok/s`）、`TTFT p50` 快 **`5.7×–10.3×`**；③ 海光 `vllm-plugin-das #820` 已合入 `0.36 ReplaySSM`，规避旧版 SGLang 开串行 MTP 后并发上限从 `174` 暴跌至 `34`（社区 `32K` 定制 `DFlash-2` 极速包列为二阶段短上下文实验轨道，详见 §2.4） |
| **模型权重与多模态** | **`hygon/Qwen4-35B-A3B-channel-w8a8-slimquant`**（默认常驻视觉塔；纯代码池可选 `--language-model-only`） | 海光 BW 实测 **INT8 矩阵乘算力是 BF16 的 `2.4×`**；`SlimQuant W8A8` 走 `AITER` MoE 后端，官方评测 `HumanEval 95.33%`（仅差母模型 `-0.40 pp`）、`MATH-500 94.53% (+0.13 pp)`、`GSM8K 96.00% (0.00 pp)`，显著优于走 `triton` 后端且 `HumanEval` 掉点 `-2.44 pp`（`93.90%`）的 `Channel-w8a8-fp8-compressed-tensors`；`FlagOS BF16` 因长文 Prefill 极慢且开 MTP 反向降速被排除 |
| **最小算力积木与拓扑** | **半机黄金单元（`1 Socket · 4 卡 = 2 × (TP2+EP2)`）→ 双半机合流 `4 × (TP2+EP2)`** | 精准命中模型几何奇点：10 层 QSA 恰有 **`2` 个 KV Head** → `TP=2` 每卡 1 头**零复制**（消除现网 `TP=4` 的 `2×` KV/`4×` Indexer 复制）；`EP=2` 每卡承载 `128` 个**完整 `2048×512` 宽度**专家（不切碎窄矩阵）；双卡 `1-hop HSW` 并行使 `64K–256K` 冷启/多图首字 TTFT 较 `8×TP1` 快 **`~45%`**，单池深度达 `8×TP1` 的 `2.2×+`；实验期拆为半机 A (`:30010`) vs 半机 B (`:30020`) 同窗 OFAT A/B，转产零重装合流 `:8000` |
| **20.48B PLE 表位置** | **`--engram-config '{"cpu_offload":false}'`（全量常驻 144GB HBM3）** | 释放 `144GB` 大显存专属红利：主干 + 视觉塔 + MTP 在 `TP2+EP2` 下仅 `~19.0 GiB/卡`，即使整张 `20.48B` INT8 PLE 表常驻显存，单卡总权重仅 `28.55–38.10 GiB`（`< 27%`），单 `TP2` 实例仍净留 **`163.8–182.8 GiB` KV 池（`1,660 万–1,860 万` FP8 KV tokens）**；宿主机 PLE 内存立降为 **`0 GiB`**，根治 `67` 次 `cgroup OOM` 与 PCIe `ACS+` 查表瓶颈 |
| **投机解码与防冻结** | **`--use-replayssm` + 内置 MTP（初设 `K=1`，Wave 1 接受长度 `≥2.8` 晋级 `K=3`）+ `chunk=8192`** | `chunked_prefill (8192)` 消除长文阻塞导致的现网 `TPOT 均值 2,213 ms` 多秒级冻结；`ReplaySSM` 将每槽位 `61.41 MiB` GDN 状态锁定为单份；按 `E=256` 专家带宽放大定律，在单实例日均 `~6` 并发下以 `K=1` 安全起步，同窗 A/B 验证接受长度与 `index_share_for_mtp_iteration` 收益后平滑升 `K=3` |

---

## 一、 现网 `3 × TP4` 故障根因解剖与多模态/混合张量几何基线

### 1.1 现网遥测病灶还原

在重构前，线上 `Qwen4-35B-A3B` 采用 `3 × TP4`（旧版 vLLM，`max_model_len=262144`，`gpu_memory_utilization=0.95`）运行，暴露三大结构性故障：
1. **单卡效率全集群垫底**：4 卡实例总输出仅 `46.2–48.4 tok/s`（折合 **`11.55–12.10 tok/s/card`**，仅为同集群 `DeepSeek-V4-Flash` 的 `44%`），白天算力饱和度却高达 `92.1%`，而 KV 峰值仅用掉 `22.9%–26.1%`（`74%` 显存闲置）。
2. **极端右偏长尾冻结**：`TPOT P95 = 390–483 ms`，但 **`TPOT 均值` 高达 `2,213–2,303 ms`（均值反超 P95 达 `4.6×`）**，滑窗 `TTFT P95` 触顶 `119.7–156.0 s`。
3. **宿主机高频 OOMKill**：两台承载节点累计记录 **`67` 次宿主机 `cgroup OOM`（`7 + 60`）**。

### 1.2 四大核心模块（混合骨干 + 视觉塔 + PLE + MTP）精确几何基线

核对 [vLLM 官方 Qwen4-35B-A3B 配方 (`#77136`)](https://recipes.vllm.ai/Qwen/Qwen4-35B-A3B)、上游 `config.json` 与海光 `SlimQuant W8A8` 权重清单，全部容量统一按二进制真实显存口径（`1 GiB = 1024^3 Bytes`）核算如下：

| 组件模块 | 核心架构与 `config.json` 关键参数 | `TP2+EP2` 单卡权重 (`W8A8`) | 单序列运行时状态 / KV 增长机制 |
| :--- | :--- | ---: | :--- |
| **40 层混合语言骨干** (`30 × GDN + 10 × QSA`) | `40` 层 (`10 × [3 GDN + 1 QSA]`), `hidden=2048`；每层 `256` 路由专家 (`top-8`, **`moe_intermediate_size=512`**) + `1` 共享专家；原生上下文 `1,048,576` (1M) | `~15.60 GiB/卡`（每卡驻留 `128` 个完整 `512` 维路由专家 + 分片注意力） | **仅 10 层 QSA 线性增长 KV**：`16 Q / 2 KV` (`head_dim=256`, RoPE `64`) + MQA Indexer (`4 Q / 1 K`, `head_dim=128`, 压缩比 `4`, 检索预算 `512` 块 = `2,048` tok)；**30 层 GDN** (`32 V / 16 QK`, `head_dim=128`, `conv_k=4`) 持固定并发槽状态 |
| **原生多模态视觉编码塔** (`Vision Encoder + Merger`) | 原生多模态 ViT + 2D 交错 M-RoPE 空间投影器，支持文本 + 高分 UI 截图 + 多图架构走查 + 视频帧；通过 `--language-model-only` 可按需跳过加载 | `~2.20 GiB/卡`（纯文本模式立省该权重及 `~3.0 GiB/卡` 非静态激活余量） | 视觉特征投影后转化为等效序列 tokens 进入 QSA KV 与 GDN 状态：**单张 1080p 截图约 `2,400–2,600` tokens**，**单张 4K 大图封顶 `~4,096` tokens**；配合 `--mm-processor-cache-gb 4` 与 Prefix Caching 缓存图像哈希 |
| **第 2 层 N-gram PLE 表** (`10M` 词条静态嵌入) | 第 2 层外挂 `10,000,000` 词条静态查找表（`20.48B` 参数，BF16 原生 `41.0 GB`，INT8/FP8 `~20.5 GB`） | `9.55 ~ 19.10 GiB/卡`（分片 `9.55 GiB`，未分片全驻 `19.10 GiB`） | 锁定 `--engram-config '{"cpu_offload":false}'` 常驻 HBM3：查找延迟微秒级，**宿主机 DDR5 PLE 占用恒为 `0 GiB`** |
| **内置多步训练 MTP 头** (`1` 层 `~2B` 投机草稿头) | 原生多步训练 MTP 模块（非外挂独立小模型），支持 `num_speculative_tokens = 1..3` 与 `index_share_for_mtp_iteration` | `~1.20 GiB/卡`（非 PLE 主干+ViT+MTP 合计 **`~19.00 GiB/卡`**） | 启用 `--use-replayssm` 后，多步草稿验证通过状态快照回放完成，**不再按 `K+1` 倍增 30 层 GDN 状态槽位** |

### 1.3 单序列精确 KV 与 GDN 状态字节数学公式

| 缓存 / 状态科目 | 精确几何计算式 | `BF16` 口径 | `fp8_e4m3` + `fp8` Indexer（锁定） | 工程含义 |
| :--- | :--- | ---: | ---: | :--- |
| **10 层 QSA 主 KV Cache** | `10 × 2(K,V) × 2_kv × 256` = `10,240 elem/tok` | `20,480 B/tok` (`20.00 KiB`) | **`10,240 B/tok` (`10.00 KiB`)** | `256K` 满序列整实例仅 **`2.50 GiB`**（单卡 `1.25 GiB`） |
| **10 层 QSA 压缩 Indexer** | `10 × (1 × 128) / 4` = `320 elem/tok` | `640 B/tok` (`0.625 KiB`) | **`320 B/tok` (`0.3125 KiB`)** | `256K` 满序列整实例仅 **`0.078 GiB`** |
| **合计每 Token KV 增量** | 主 KV + 压缩 Indexer | `21,120 B/tok` (`20.625 KiB`) | **`10,560 B/tok` (`10.3125 KiB`)** | `64K` 仅 **`0.64 GiB`**；`256K` 仅 **`2.58 GiB`** |
| **30 层 GDN 循环矩阵状态** | `30 × 32_V × 128 × 128` (`FP32` 累加) | **`60.00 MiB / 并发槽`** | **`60.00 MiB / 并发槽`** | 与上下文长度无关，仅取决于 `max_num_seqs` |
| **30 层 GDN 短卷积状态** | `30 × (16+16+32) × 128 × 3` (`BF16`) | **`1.41 MiB / 并发槽`** | **`1.41 MiB / 并发槽`** | 合计单并发槽固定状态 **`61.41 MiB`**（单卡 `30.71 MiB`） |

**多模态 Prefix Caching 双重加速与三大现网病灶闭环解释**：
- **多模态多轮亚秒级追问机理**：在 UI 走查、前端截图改代码与架构图问答场景中，vLLM 开启 `--enable-prefix-caching --mm-processor-cache-gb 4` 后，输入图像的哈希特征与前置 token 块共同驻留缓存；只要顶层 `sglang-router` 将会话亲和路由回同一 `TP2+EP2` 实例，第 2 轮起追问将**同时跳过主机 CPU 图像预处理、视觉编码塔前向与 QSA/GDN 历史 Prefill**。
- **`TP=4` 双重几何灾难**：QSA 仅 `2` 个 KV 头，`TP=4` 迫使每对卡物理复制同一份 KV 头（`2×` 冗余）与 `1` 头 Indexer（`4×` 冗余）；同时把本就极窄的 `512` 维专家矩阵横切成 `128` 列，单卡 GEMM 算术强度崩塌，72 个 CU 大部分时间空转阻塞在每层 80+ 次跨卡 AllReduce 上。
- **`TPOT 均值 2,213 ms` 与 `67` 次 `cgroup OOM` 根因**：重预填充（`66:1`）下未做合理 `chunked_prefill` 切块，单条 `64K–256K` 冷请求连续阻塞解码步数秒；`0.95` 静态水位挤压 GDN 状态与多模态采样临时工作区导致槽位驱逐重算；默认 `cpu_offload=true` 使多实例在宿主机各自驻留 `20.5–41 GB` PLE 表，叠加高分图像解码缓冲直接击穿容器 `memory.limits`。

---

## 二、 四维定量淘汰推演、半机黄金单元与二阶段极速轨道演进

### 2.1 四套 `8 × 144GB` 并行架构定量对比

按 BW1100 单卡峰值 `354 TFLOPS`（BF16 有效 MFU `45%` ≈ `159 TFLOPS/卡`，INT8 算力 `2.4×`）、带宽 `2.4 TB/s`（平衡点 `147.5 FLOPs/Byte`）与现网 `83.4%` 前缀命中率建模：

| 评估维度 | 🏆 **锁定方案：双半机合流 `4 × (TP2+EP2)`** | 备选 A：`8 × TP1` 单卡八副本 | 备选 B：`2×(DP4+EP4)` / `DP8+EP8` | 备选 C：单机 `2P2D` Mooncake 分离 |
| :--- | :--- | :--- | :--- | :--- |
| **QSA KV 头与专家排布** | **每卡 1 个 KV 头（零复制）+ 128 个完整 `512` 维专家/卡** | 每卡 2 头 + 256 专家全驻 | 单请求注意力不跨卡分摊，跨 Socket `AllToAll` 重 | Prefill 池仅剩 4 张卡，总预填充算力减半 |
| **单实例净 KV 池 (`util=0.88`)** | **`163.8–182.8 GiB`（`1,660 万–1,860 万` tok ≈ `65×256K`）** | `~75–85 GiB`（8 个孤岛池，共享前缀重复缓存且易淘汰） | 单 Rank `~98–105 GiB`，GDN 槽位按 DP 重复占用 | P/D 两侧重复缓存或频繁跨池拷贝 |
| **`64K` 冷启 / `17%` 未命中 TTFT** | **`~1.36 s` 冷 / `~0.23 s` 热增量（快 `~45%`）** | `~2.47 s` 冷 / `~0.41 s` 热增量 | 同 `TP1`（`~2.47 s` 冷），无单请求首字加速 | `83.4%` 命中请求反而多付跨池 KV+GDN 传输税 |
| **`256K` 冷启 / `17%` 未命中 TTFT** | **`~5.43 s` 冷 / `~0.91 s` 热增量（快 `~45%`）** | `~9.87 s` 冷 / `~1.66 s` 热增量 | 同 `TP1`（`~9.87 s` 冷） | 256K + 61.4MB GDN 状态跨池传输在未开 `iommu=pt` 时极易抖动 |
| **宿主机内存与 `PCIe ACS+` 免疫** | **主机 PLE 内存 `0 GiB`；卡间纯走同 Socket `1-hop HSW`** | 驻卡则 KV 池小；卸载则 8 份抢 PCIe | 跨 NUMA Socket 集合通信受尾延迟拖累 | **高风险**：Mooncake 引擎直撞 49 桥 `ACS+` 页表锁 |
| **实验与容灾演进弹性** | **天然拆为 2 个对称半机做无偏 A/B；单实例维护保 `75%` 容量** | 8 个独立实例（但长文首字与单池容量不达标） | 单实例故障损失 `50%–100%` | P 或 D 池异常均影响整链路 |

### 2.2 为什么锁定“半机黄金单元（`1 NUMA Socket · 4 卡 = 2 × (TP2+EP2)`）”为标准底座

与集群 `Muse-Glimmer-1.5-30B` 方案保持统一的资源调度粒度，将 **1 颗 CPU Socket 及其直连 4 张 BW1100（`576.0 GiB` HBM3 = `2 × (TP2+EP2)`）** 定义为最小标准算力积木：
1. **NUMA 域物理闭环保护多模态预处理与 MTP 步进**：高分 PNG/WebP 图像解码缩放、`qwen4` 高速分词以及 `~8–18 ms` 级的 MTP 投机步进发射均依赖宿主机本地 CPU 与 DDR5 通道。通过 `numactl --cpunodebind --membind` 将半机 2 个 `TP2+EP2` Worker 及其网关锁死在同一 Socket，既确保 `Host → DCU` 视觉张量 DMA 零跨 Socket QPI/UPI 折返，又让同半机 2 个实例**共享同一份 `~56 GB` Linux 内核权重 PageCache**。
2. **两条严禁触碰的算力排布红线**：
   - **实例内红线**：任意 `TP2+EP2` 实例的 2 张卡必须位于**同一物理机、同一 NUMA Socket 内的相邻直连卡对**（标准排布：Socket 0 为 `(0,1)` 与 `(2,3)`；Socket 1 为 `(4,5)` 与 `(6,7)`；**绝对禁止跨机器或用跨 Socket 的 `(3,4)` 组 `TP2`**）。
   - **半机间弹性**：两块半机积木之间零张量通信——调优阶段分别暴露 `:30010`（Control）与 `:30020`（Challenger）执行零机器偏差同窗 A/B；生产阶段无论位于同一台 8 卡专机的双 Socket，还是跨两台服务器的空闲半机（跨机部署额外获得单机维护时 `50%` 容量零停机高可用），均通过顶层 `sglang-router` 一键无损合流。

### 2.3 MTP 投机步长（`K=1` vs `K=3`）在 BW1100 上的专家带宽放大拐点

`Qwen4-35B-A3B` 每层拥有 `E=256` 个路由专家（每 token 激活 `top-8`）。解码阶段算术强度（即使 `B=48, K=3` 亦仅 `~16.9 FLOPs/Byte`）远低于 BW1100 的 `147.5 FLOPs/Byte` 拐点，**每步解码耗时由从 HBM3 流式读取的唯一专家权重总量决定**（Coupon-Collector 效应 $E_{\text{unique}} = 256 \times [1 - (1 - 8/256)^{B \cdot (K+1)}]$）：

| 单实例活跃并发 `B` | 无投机 `K=0` 唯一专家数 | `K=1`（验证 2 tok）唯一专家数 | `K=3`（验证 4 tok）唯一专家数 | 带宽放大倍数 (`K=3 / K=0`) | 最优步长裁决规则 |
| ---: | ---: | ---: | ---: | ---: | :--- |
| `1` | `8.0` | `15.8` | `30.5` | `3.8×` | 代码/工具调用单流 `K=3` 最快（海光 BW 实测单流 `95–126 tok/s` vs `K=0` `37 tok/s`） |
| `4` | `30.5` | `57.4` | `102.0` | `3.3×` | **带宽敏感区**：若总接受长度 `< 2.6`，`K=3` 权重读取增幅超产出增幅，`K=1` 更稳 |
| **`6`（现网日均 `23÷4`）** | **`44.4`** | **`81.1`** | **`136.5`** | **`3.1×`** | **初始上线默认 `K=1`**；Wave 1 实测总接受长度 **`≥ 2.8 tok/步`** 则晋级 `K=3` |
| `8` | `57.4` | `102.0` | `163.3` | `2.8×` | 同上，同步测试 `"index_share_for_mtp_iteration":true` 降低 QSA Indexer 多步开销 |
| `16+` | `102.0+` | `163.3+` | `222.4 → 251.6` | `≤ 2.2× → 1.5×` | 基础批次已接近读满 256 专家，多验证草稿几乎零额外专家带宽税，`K=3` 全面占优 |

### 2.4 架构翻转触发条件与二阶段 `DFlash-2` 极速轨道定位

1. **主生产轨道（`vLLM 0.33+/0.36 + 内置 ReplaySSM MTP`，覆盖 `256K + 原生多模态`）vs 二阶段 `DFlash-2` 极速实验轨道**：
   - [FlitAI 海光 BW1000 DFlash-2 专项优化实测](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-bw1000-optimization)表明：在 2 张海光 BW 上通过 32 项源码定制补丁（`gpuworks-runner:dtk26.04-sglang0.5.23-r1`）配合外挂 `RadixArk/Qwen4-35B-A3B-Dflash2`（`block_size=8` 并行草稿，平均接受长度 `5.5–6.2`），可将双卡单流代码推至 **`332.6 tok/s`**、单流对话 **`214.5 tok/s`**、64 并发输出 **`4,050.7 tok/s`**。
   - **为何当前不直接把该定制镜像作为 `256K + 多模态` 主生产底座**：该定制模板当前锁定 `--context-length 32768`（KV 池仅 `31.7 万–33.1 万` tokens，且去除了部分多模态 2D M-RoPE 动态分支以压减纯文本小核），无法承载现网 `64K–256K`（`66:1` 重预填充）与多图视觉 Agent 主流量，且依赖未合入上游主线的 32 处私有补丁。
   - **演进分工**：`256K + 多模态` 主生产池**唯一锁定本方案 `DTK 26.10 vLLM 0.33+/0.36 + SlimQuant W8A8 + ReplaySSM MTP`**；若后续有独立 `≤ 32K` 纯代码低延迟补全专池需求，或待海光 `HYGON-AI/vllm-plugin-das` / `sglang-das` 主线正式合入 `Qwen4 DFlash-2 + 256K QSA` 后，直接复用本方案 §六 的双半机擂台发起 `Track B (DFlash-2 block=8 vs ReplaySSM MTP)` 同窗评测晋级。
2. **其余三项架构翻转边界**：
   - **何时才切 `8 × TP1`**：仅当平均输入长期 `< 16K`、无多图并发、冷启 `TTFT` SLA 放宽至 `> 3.0 s` 且单机持续活跃解码并发常年 `> 64` 路时。
   - **何时才评 `HCU Mooncake` PD 分离**：必须同时满足宿主机已开启 `iommu=pt` + 49 桥关闭 `PCIe ACS`，且前缀命中率跌破 `50%` 或单机生成需求突破 `1,500 tok/s`。
   - **何时才开 PLE 主机共享内存卸载（`{"cpu_offload":true,"dp_shared_memory":true}`）**：仅当单实例必须同时驻留 `> 60` 条满 `256K`（或开放 `1M` 上下文）且宿主机空闲内存保底 `≥ 128 GiB` 时。

---

## 三、 四级精确显存账本与多模态混合并发容量边界

### 3.1 单卡 → 单实例 → 单半机 → 双半机四级显存精确账本（多模态常驻 `util = 0.88`）

| 显存科目 | 单张 BW1100 (`144.0 GiB`) | 单 `TP2+EP2` 实例 (`288.0 GiB`) | 单半机实验单元 (`2×(TP2+EP2)`, `576.0 GiB`) | 双半机合流生产池 (`4×(TP2+EP2)`, `1,152.0 GiB`) |
| :--- | ---: | ---: | ---: | ---: |
| **vLLM 静态分配预算 (`0.88`)** | `126.72 GiB` | `253.44 GiB` | `506.88 GiB` | `1,013.76 GiB` |
| **其中：非 PLE 主干 + 视觉塔 + 2B MTP (`SlimQuant W8A8`)** | `~19.00 GiB` | `~38.00 GiB` | `~76.00 GiB` | `~152.00 GiB` |
| **其中：20.48B INT8 PLE 表 (`cpu_offload: false`)** | `9.55 ~ 19.10 GiB` | `19.10 ~ 38.20 GiB` | `38.20 ~ 76.40 GiB` | `76.40 ~ 152.80 GiB` |
| **其中：30 层 GDN 状态池 (`max_num_seqs=32`, `ReplaySSM`)** | `0.96 GiB` | `1.92 GiB` | `3.84 GiB` | `7.68 GiB` |
| **其中：编译工作区 / `chunk=8192` / Decode 图 (`bs≤32`)** | `~5.80 GiB` | `~11.60 GiB` | `~23.20 GiB` | `~46.40 GiB` |
| **其中：净可用 QSA + Indexer KV 池 (`fp8_e4m3`)** | **`81.86 ~ 91.41 GiB`** | **`163.72 ~ 182.82 GiB`** | **`327.44 ~ 365.64 GiB`** | **`654.88 ~ 731.28 GiB`** |
| **非静态保留区 (`0.12`)：DTK / RCCL 通信缓冲** | `~5.80 GiB` | `~11.60 GiB` | `~23.20 GiB` | `~46.40 GiB` |
| **非静态保留区：多模态高分多图 ViT 瞬态激活峰值** | **`~3.00 GiB`** | **`~6.00 GiB`** | **`~12.00 GiB`** | **`~24.00 GiB`** |
| **非静态保留区：纯防 OOM 与驱动碎片净安全余量** | **`~8.48 GiB`** | **`~16.96 GiB`** | **`~33.92 GiB`** | **`~67.84 GiB`** |

> **纯文本/代码高密专池增量红利**：若某业务池确无图像/视频输入，追加 `--language-model-only` 可额外释放 `~2.20 GiB/卡` 视觉塔权重与 `~3.00 GiB/卡` 瞬态激活峰值，允许将 `--gpu-memory-utilization` 微调至 `0.90`（单实例净 KV 池进一步扩至 `~193 GiB` ≈ `1,960 万` tokens）。多模态池则**严禁超过 `0.90`**（推荐锁定 `0.88`）。

**启动控制台日志一眼验真标准**：
- **正常态（必须全部命中）**：① MoE 后端命中 `aiter`、QSA 后端命中 `boltops`；② PLE/Engram 打印 `cpu_offload=False`（`free -g` 确认宿主机内存无 `20+ GiB/实例` 阶跃增长）；③ 单 `TP2+EP2` 实例打印可用 KV Cache 容量落在 **`16,000,000 ~ 18,600,000 tokens`** 区间；④ `FULL_DECODE_ONLY` 图捕获覆盖 `[1, 2, 4, 8, 12, 16, 24, 32]` 全尺寸且无回退报错。
- **异常阻断态（立即停机排查）**：若可用 KV tokens 跌破 `8,000,000`（说明 `--kv-cache-dtype fp8_e4m3` 未生效退回 BF16，或 GDN 状态因漏加 `--use-replayssm` 被 MTP 倍增），或宿主机 RSS 暴涨 `> 25 GiB/实例`（`cpu_offload` 未关闭），立即阻断切流。

### 3.2 多模态与长代码混合负载下的精确 KV 容量与活跃并发护栏

将图像与视频帧折算为等效总序列长度 $L_{\text{total}} = L_{\text{text}} + L_{\text{visual}}$ 后（保守按单实例净 KV 池下限 `163.8 GiB` + 单活跃槽 `61.41 MiB` GDN 状态核算）：

| 典型业务场景与等效总长度 $L_{\text{total}}$ | 单序列物理 KV (`fp8_e4m3`) | 单 `TP2+EP2` 理论满载 | 单半机 (`2×TP2`) `85%` 红线驻留容量 | 单半机推荐活跃并发 (`max_num_seqs × 2`) |
| :--- | ---: | ---: | :--- | :--- |
| **UI 截图 + 代码编辑**（2 张 1080p 图 `5.0K` + `27.0K` 代码 = **`32K`**） | `0.32 GiB` | `508 路` | **`863 路`**（整机双半机 `1,726 路`） | **`32 ~ 64 路`**（每实例 `16 ~ 32`） |
| **多图架构对比 + 仓库上下文**（4 张 4K 图 `16.4K` + `47.6K` 文本 = **`64K`**） | `0.64 GiB` | `254 路` | **`431 路`**（整机双半机 `862 路`） | **`24 ~ 48 路`**（每实例 `12 ~ 24`） |
| **超长多轮 Agent / 文档走查**（多图 `12.0K` + `116.0K` 上下文 = **`128K`**） | `1.29 GiB` | `127 路` | **`215 路`**（整机双半机 `430 路`） | **`16 ~ 32 路`**（每实例 `8 ~ 16`） |
| **极限全仓重构**（架构图 `8.0K` + `248.0K` 全仓代码 = **`256K`**） | `2.58 GiB` | `63 路` | **`107 路`**（整机双半机 `214 路`） | **`12 ~ 24 路`**（每实例 `6 ~ 12`） |

---

## 四、 完整可落地部署脚本、`DTK 26.10` 七条红线与 K8s 清单

### 4.1 宿主机 S0 准入与 `DTK 26.10` 容器运行七条刚性红线

对接仓库已合入的海光 S0 驱动/固件无侵入预检规范与 `DTK 26.10` 分阶段升级方案（[0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md)），上机前必须逐条核验：

1. **宿主机 S0 `dtk2610_ready` 硬门禁**：宿主机 `rock` 内核驱动必须 `>= 6.4.2`（推荐 `rock-6.4.2-V2.1.0.el8/el7.x86_64.rpm`），`/dev/kfd` 与 `/dev/mkfd` 均为合法字符设备（`S0Auditor` 判定 `dtk2610_ready == True`），且 `hy-smi --showproductname --showserial --showfwinfo` 确认 8 张卡硬件步进与固件一致（无异常早期工程样卡）。
2. **严禁挂载宿主机 `/opt/dtk`**：容器**只允许只读挂载 `-v /opt/hyhal:/opt/hyhal:ro`**，绝对禁止将宿主机旧版 `/opt/dtk` 挂入 `DTK 26.10` 容器覆盖镜像内置 `LLVM 22 (Code Object V6)` 与 `AITER` 算子库。
3. **三设备全透传与 `vendor.sh` 环境初始化**：容器必传 `--device=/dev/kfd --device=/dev/mkfd --device=/dev/dri --group-add video`（漏传 `/dev/mkfd` 会导致 `Open mkfd failed` 及 `hy-smi` 功耗/利用率采集中断）；入口命令统一走 `bash -lc` 以自动加载 `/etc/profile.d/vendor.sh`。
4. **编译器与 ABI 保护**：启动脚本显式执行 `unset TRITON_HIP_CLANG_PATH`（保留 `DTK 26.10` 镜像内 `clang-18` + `clang-22` 双编译器路由），且任何离线补包严守 `pip install --no-deps`，维持镜像内 `numpy==1.26.4`（`< 2.0`）C ABI 不被篡改。
5. **双设备可见性变量与 `numactl` 能力自适配**：同时导出 `HIP_VISIBLE_DEVICES` 与 `CUDA_VISIBLE_DEVICES`（严禁用已废弃的 `DCU_VISIBLE_DEVICES`）；脚本自动探测容器是否具备 `CAP_SYS_NICE`（无权限时从 `numactl --cpunodebind --membind` 平滑降级为 `numactl --cpunodebind`，避免容器启动直接退出）。
6. **强制使用原生 `Docker / containerd` 运行时（禁用 `PRoot` 包装层）**：[FlitAI 海光 BW 容器运行时对比实测](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-bw1000-optimization)证实，当单步解码压入 `< 20 ms` 区间后，基于 `PRoot / ptrace` 系统调用拦截的无特权容器运行时每步固定引入 `~3.5 ms` 宿主开销（导致单流吞吐直接掉速 `17%`）。生产与 `InferBench Study` 节点一律采用原生 `Docker` 或 `containerd` 直通。
7. **强制挂载持久化编译缓存卷（破解 11–19 分钟冷编译）**：[FlitAI 海光 BW 首次启动实测](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-hygon-bw-benchmark)记录 `Qwen4-35B-A3B` 首次冷启动需经历 **11 ~ 19 分钟**的 AITER / Triton / `torch.compile` 编译。将宿主机本地 NVMe 目录挂载至容器 `/cache/qwen4_dtk2610` 并绑定 `VLLM_CACHE_ROOT`、`TRITON_CACHE_DIR` 与 `TORCHINDUCTOR_CACHE_DIR`，可将后续每次重启或参数微调拉起时间从 `~15 分钟` 压缩至 **`< 90 秒`**。

### 4.2 生产加固版双模启动脚本（支持半机 A/B 实验与整机四实例合流）

```bash
#!/usr/bin/env bash
# 文件名: start_qwen4_bw1100_4xtp2ep2.sh
# 用法 1 — 实验期拉起半机 A (Socket 0, 卡 0,1 & 2,3 -> Router :30010):
#   DEPLOY_MODE=half_node HALF_TAG=A NUMA_NODE=0 BASE_PORT=8100 ROUTER_PORT=30010 ./start_qwen4_bw1100_4xtp2ep2.sh
# 用法 2 — 实验期拉起半机 B (Socket 1, 卡 4,5 & 6,7 -> Router :30020):
#   DEPLOY_MODE=half_node HALF_TAG=B NUMA_NODE=1 GPU_PAIR_0=4,5 GPU_PAIR_1=6,7 BASE_PORT=8200 ROUTER_PORT=30020 ./start_qwen4_bw1100_4xtp2ep2.sh
# 用法 3 — 生产期整机一键拉起 4×(TP2+EP2) + 顶层亲和网关 (:8000):
#   DEPLOY_MODE=full_node ROUTER_PORT=8000 ./start_qwen4_bw1100_4xtp2ep2.sh
set -euo pipefail

DEPLOY_MODE="${DEPLOY_MODE:-full_node}"   # full_node | half_node
HALF_TAG="${HALF_TAG:-A}"
MODEL_DIR="${MODEL_DIR:-/models/Qwen4-35B-A3B-channel-w8a8-slimquant}"
SERVED_NAME="${SERVED_NAME:-Qwen4-35B-A3B}"
CACHE_ROOT="${CACHE_ROOT:-/cache/qwen4_dtk2610}"
DEFAULT_LOG_DIR="$([ "$DEPLOY_MODE" == "half_node" ] && echo "./logs_half_${HALF_TAG}" || echo "./logs_full_node")"
LOG_DIR="${LOG_DIR:-$DEFAULT_LOG_DIR}"
BASE_PORT="${BASE_PORT:-8100}"
ROUTER_PORT="${ROUTER_PORT:-8000}"
LOCAL_SCHEME="${LOCAL_SCHEME:-http}"
LOCAL_HOST="${LOCAL_HOST:-127.0.0.1}"
DRY_RUN="${DRY_RUN:-0}"

# 核心可调超参（供 InferBench Study Wave 1~4 单变量覆写）
MTP_TOKENS="${MTP_TOKENS:-1}"             # Wave 1 对比: 1 vs 3 (STAGE1_NO_MTP=1 时置 0)
MTP_INDEX_SHARE="${MTP_INDEX_SHARE:-1}"   # 1=开启 index_share_for_mtp_iteration 降低 QSA 检索开销
STAGE1_NO_MTP="${STAGE1_NO_MTP:-0}"       # 1=彻底关闭 MTP 做首轮排障基线
CHUNK_SIZE="${CHUNK_SIZE:-8192}"          # Wave 2 对比: 8192 vs 4096
MAX_SEQS="${MAX_SEQS:-32}"                # Wave 3 对比: 32 vs 48
GPU_UTIL="${GPU_UTIL:-0.88}"              # Wave 3 对比: 0.88 vs 0.90 (多模态严禁 >0.90)
CACHE_THRESH="${CACHE_THRESH:-0.55}"      # Wave 4 对比: 0.55 vs 0.40
CONTEXT_LEN="${CONTEXT_LEN:-262144}"      # 默认开放 256K
MM_CACHE_GB="${MM_CACHE_GB:-4}"           # 多模态处理器特征缓存 (GiB); 纯文本模式自动忽略
TEXT_ONLY="${TEXT_ONLY:-0}"               # 1=追加 --language-model-only 跳过视觉塔
USE_RUST_FE="${USE_RUST_FE:-1}"           # 1=启用 VLLM_USE_RUST_FRONTEND=1; 异常时置 0 秒级回退
COMPAT_VLLM_028="${COMPAT_VLLM_028:-0}"   # 1=兼容存量 vllm:0.28.1-dtk2610 镜像
MTP_METHOD="${MTP_METHOD:-mtp}"           # 0.28.1 旧镜像若需可覆写为 qwen4_exp_mtp

mkdir -p "$LOG_DIR" "$CACHE_ROOT"

# 加载 DTK 26.10 vendor 动态库路径并保护双 Clang 工具链
if [[ -f /etc/profile.d/vendor.sh ]]; then
  # shellcheck disable=SC1091
  source /etc/profile.d/vendor.sh
fi
unset TRITON_HIP_CLANG_PATH
unset DCU_VISIBLE_DEVICES
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY

# 离线断网防挂死 (根治 sglang-router v0.3.2 后台外网下载 Tokenizer 阻塞 120s 缺陷: sglang#29764)
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export VLLM_USE_MODELSCOPE=false
export VLLM_SERVER_DEV_MODE="${VLLM_SERVER_DEV_MODE:-1}"
export VLLM_ROCM_USE_AITER=1
export VLLM_HCU_QSA_BACKEND=boltops
export VLLM_USE_RUST_FRONTEND="$USE_RUST_FE"
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1

# 绑定宿主机 NVMe 持久化编译缓存，将二次重启从 ~15 分钟压至 <90 秒
export VLLM_CACHE_ROOT="${CACHE_ROOT}/vllm"
export TRITON_CACHE_DIR="${CACHE_ROOT}/triton"
export TORCHINDUCTOR_CACHE_DIR="${CACHE_ROOT}/inductor"
mkdir -p "$VLLM_CACHE_ROOT" "$TRITON_CACHE_DIR" "$TORCHINDUCTOR_CACHE_DIR"

declare -a PAIRS=()
declare -a NUMAS=()
if [[ "$DEPLOY_MODE" == "half_node" ]]; then
  NUMA_NODE="${NUMA_NODE:-0}"
  PAIRS=("${GPU_PAIR_0:-0,1}" "${GPU_PAIR_1:-2,3}")
  NUMAS=("$NUMA_NODE" "$NUMA_NODE")
else
  PAIRS=("0,1" "2,3" "4,5" "6,7")
  NUMAS=("0"   "0"   "1"   "1")
fi

# 拓扑防呆：严禁跨 NUMA Socket 卡对 (3,4) 组成 TP2
for pair in "${PAIRS[@]}"; do
  if [[ "$pair" == "3,4" || "$pair" == "4,3" ]]; then
    echo "[FATAL] Cross-socket GPU pair (${pair}) is strictly forbidden for TP2+EP2!" >&2
    exit 2
  fi
done

run_with_numa() {
  local node="$1"
  shift
  if command -v numactl >/dev/null 2>&1; then
    if numactl --cpunodebind="$node" --membind="$node" true >/dev/null 2>&1; then
      numactl --cpunodebind="$node" --membind="$node" "$@"
      return
    elif numactl --cpunodebind="$node" true >/dev/null 2>&1; then
      numactl --cpunodebind="$node" "$@"
      return
    fi
  fi
  "$@"
}

declare -a EXTRA_FLAGS=()
if [[ "$COMPAT_VLLM_028" != "1" ]]; then
  EXTRA_FLAGS+=(--attention-config.indexer_kv_dtype fp8 --use-replayssm)
fi
if [[ "$TEXT_ONLY" == "1" ]]; then
  EXTRA_FLAGS+=(--language-model-only)
else
  EXTRA_FLAGS+=(--mm-processor-cache-gb "$MM_CACHE_GB")
fi
if [[ "$STAGE1_NO_MTP" != "1" && "$MTP_TOKENS" -gt 0 ]]; then
  if [[ "$MTP_INDEX_SHARE" == "1" && "$COMPAT_VLLM_028" != "1" ]]; then
    SPEC_JSON="{\"method\":\"${MTP_METHOD}\",\"num_speculative_tokens\":${MTP_TOKENS},\"index_share_for_mtp_iteration\":true}"
  else
    SPEC_JSON="{\"method\":\"${MTP_METHOD}\",\"num_speculative_tokens\":${MTP_TOKENS}}"
  fi
  EXTRA_FLAGS+=(--speculative-config "$SPEC_JSON")
fi

# 固化本次运行指纹供 InferBench Study 审计溯源
cat > "${LOG_DIR}/active_profile.json" <<EOF
{
  "deploy_mode": "${DEPLOY_MODE}",
  "half_tag": "${HALF_TAG}",
  "model_dir": "${MODEL_DIR}",
  "mtp_tokens": ${MTP_TOKENS},
  "stage1_no_mtp": ${STAGE1_NO_MTP},
  "chunk_size": ${CHUNK_SIZE},
  "max_num_seqs": ${MAX_SEQS},
  "gpu_memory_utilization": ${GPU_UTIL},
  "router_cache_threshold": ${CACHE_THRESH},
  "text_only": ${TEXT_ONLY},
  "router_port": ${ROUTER_PORT}
}
EOF

declare -a WORKER_URLS=()
for idx in "${!PAIRS[@]}"; do
  PAIR="${PAIRS[$idx]}"
  NUMA="${NUMAS[$idx]}"
  PORT=$((BASE_PORT + idx))
  WORKER_URLS+=("${LOCAL_SCHEME}://${LOCAL_HOST}:${PORT}")
  echo "[Qwen4-${HALF_TAG}-W${idx}] GPUs=${PAIR} (NUMA=${NUMA}) -> :${PORT} (MTP=${MTP_TOKENS}, chunk=${CHUNK_SIZE}, seqs=${MAX_SEQS}, util=${GPU_UTIL})"
  if [[ "$DRY_RUN" == "1" ]]; then
    continue
  fi
  HIP_VISIBLE_DEVICES="$PAIR" CUDA_VISIBLE_DEVICES="$PAIR" \
    run_with_numa "$NUMA" \
    vllm serve "$MODEL_DIR" \
      --served-model-name "$SERVED_NAME" \
      --host 0.0.0.0 \
      --port "$PORT" \
      --trust-remote-code \
      --tokenizer-mode qwen4 \
      --tensor-parallel-size 2 \
      --enable-expert-parallel \
      --attention-backend FLASH_ATTN \
      --moe-backend aiter \
      --kv-cache-dtype fp8_e4m3 \
      --engram-config '{"cpu_offload":false}' \
      --max-model-len "$CONTEXT_LEN" \
      --max-num-seqs "$MAX_SEQS" \
      --enable-chunked-prefill \
      --max-num-batched-tokens "$CHUNK_SIZE" \
      --gpu-memory-utilization "$GPU_UTIL" \
      --enable-prefix-caching \
      --prefix-match-unit 64 \
      --async-scheduling \
      --enable-auto-tool-choice \
      --tool-call-parser qwen4 \
      --reasoning-parser qwen4 \
      --compilation-config "$([ "$MAX_SEQS" -gt 32 ] && echo "{\"cudagraph_mode\":\"FULL_DECODE_ONLY\",\"decode_cudagraph_capture_request_sizes\":[1,2,4,8,12,16,24,32,${MAX_SEQS}]}" || echo '{"cudagraph_mode":"FULL_DECODE_ONLY","decode_cudagraph_capture_request_sizes":[1,2,4,8,12,16,24,32]}')" \
      "${EXTRA_FLAGS[@]}" \
      > "${LOG_DIR}/vllm_w${idx}_${PORT}.log" 2>&1 &
done

if [[ "$DRY_RUN" == "1" ]]; then
  echo "[DRY_RUN] Validation passed. Profile written to ${LOG_DIR}/active_profile.json"
  exit 0
fi

# 首次冷编译最高可达 11~19 分钟，轮询上限设为 400 × 3s = 1200s
for idx in "${!PAIRS[@]}"; do
  PORT=$((BASE_PORT + idx))
  WORKER_HEALTH="${LOCAL_SCHEME}://${LOCAL_HOST}:${PORT}/health"
  echo "[Qwen4-${HALF_TAG}-W${idx}] Waiting for ${WORKER_HEALTH} (up to 1200s for cold AITER compile)..."
  for _ in $(seq 1 400); do
    if curl -fsS --noproxy '*' "$WORKER_HEALTH" >/dev/null 2>&1; then
      break
    fi
    sleep 3
  done
  curl -fsS --noproxy '*' "$WORKER_HEALTH" >/dev/null
  grep -E "KV cache size|aiter|boltops|cpu_offload|cudagraph" "${LOG_DIR}/vllm_w${idx}_${PORT}.log" | tail -n 6 || true
done

echo "[Router] Starting offline-hardened cache-aware sglang-router on :${ROUTER_PORT} (threshold=${CACHE_THRESH})..."
run_with_numa "${NUMAS[0]}" \
  python3 -m sglang_router.launch_router \
    --model-path "$MODEL_DIR" \
    --tokenizer-path "$MODEL_DIR" \
    --policy cache_aware \
    --cache-threshold "$CACHE_THRESH" \
    --balance-abs-threshold 3 \
    --balance-rel-threshold 1.5 \
    --host 0.0.0.0 \
    --port "$ROUTER_PORT" \
    --worker-urls "${WORKER_URLS[@]}" \
    > "${LOG_DIR}/router_${ROUTER_PORT}.log" 2>&1 &

ROUTER_MODELS_URL="${LOCAL_SCHEME}://${LOCAL_HOST}:${ROUTER_PORT}/v1/models"
for _ in $(seq 1 30); do
  if curl -fsS --noproxy '*' "$ROUTER_MODELS_URL" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
curl -fsS --noproxy '*' "$ROUTER_MODELS_URL" | head -c 400
echo ""
echo "[READY] Qwen4-35B-A3B (${DEPLOY_MODE}) listening on :${ROUTER_PORT}"
```

### 4.3 标准化 `DTK 26.10` Docker 启动脚本与 K8s `Recreate` 生产清单

#### （1）裸金属 / 演练节点 Docker 容器一键拉起 (`deploy/docker_run_bw1100_dtk2610.sh`)

```bash
#!/usr/bin/env bash
# 文件名: deploy/docker_run_bw1100_dtk2610.sh
# 红线核验: 只挂载 /opt/hyhal (禁挂 /opt/dtk), 透传 /dev/kfd + /dev/mkfd + /dev/dri, 持久化 NVMe 编译缓存
set -euo pipefail

IMAGE="${IMAGE:-hygon-vllm:0.33.0-ubuntu22.04-dtk2610-py3.12}"
CONTAINER_NAME="${CONTAINER_NAME:-qwen4-35b-a3b-bw1100}"
HOST_MODEL_DIR="${HOST_MODEL_DIR:-/data/models/Qwen4-35B-A3B-channel-w8a8-slimquant}"
HOST_CACHE_DIR="${HOST_CACHE_DIR:-/data/nvme_cache/qwen4_dtk2610}"
HOST_WORK_DIR="${HOST_WORK_DIR:-$(pwd)}"

# S0 宿主机前置快速断言
test -c /dev/kfd  || { echo "[FATAL] /dev/kfd missing on host" >&2; exit 1; }
test -c /dev/mkfd || { echo "[FATAL] /dev/mkfd missing on host (check rock >= 6.4.2-V2.1.0)" >&2; exit 1; }
mkdir -p "$HOST_CACHE_DIR"

docker run -d \
  --name "$CONTAINER_NAME" \
  --network=host \
  --ipc=host \
  --device=/dev/kfd \
  --device=/dev/mkfd \
  --device=/dev/dri \
  --group-add video \
  --cap-add=SYS_PTRACE \
  --cap-add=SYS_NICE \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1:-1 \
  --ulimit stack=67108864:67108864 \
  -v /opt/hyhal:/opt/hyhal:ro \
  -v "${HOST_MODEL_DIR}:/models/Qwen4-35B-A3B-channel-w8a8-slimquant:ro" \
  -v "${HOST_CACHE_DIR}:/cache/qwen4_dtk2610" \
  -v "${HOST_WORK_DIR}:/workspace" \
  -w /workspace \
  "$IMAGE" \
  bash -lc "./start_qwen4_bw1100_4xtp2ep2.sh && sleep infinity"
```

#### （2）Kubernetes 半机黄金单元生产清单 (`deploy/k8s_half_node_bw1100.yaml`，整机合流清单见 `deploy/k8s_full_node_bw1100.yaml`)

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: qwen4-35b-a3b-bw1100-half-a
  labels:
    app: qwen4-35b-a3b
    half-unit: half-a
spec:
  replicas: 1
  strategy:
    # 独占 DCU 卡节点严禁 RollingUpdate，避免新 Pod 无卡 Pending 死锁
    type: Recreate
  selector:
    matchLabels:
      app: qwen4-35b-a3b
      half-unit: half-a
  template:
    metadata:
      labels:
        app: qwen4-35b-a3b
        half-unit: half-a
    spec:
      containers:
        - name: vllm-qwen4-halfnode
          image: hygon-vllm:0.33.0-ubuntu22.04-dtk2610-py3.12
          imagePullPolicy: IfNotPresent
          command: ["bash", "-lc"]
          args:
            - |
              set -euo pipefail
              DEPLOY_MODE=half_node HALF_TAG=A NUMA_NODE=0 \
              GPU_PAIR_0=0,1 GPU_PAIR_1=2,3 BASE_PORT=8100 ROUTER_PORT=30010 \
              /workspace/start_qwen4_bw1100_4xtp2ep2.sh && wait
          env:
            - name: HF_HUB_OFFLINE
              value: "1"
            - name: TRANSFORMERS_OFFLINE
              value: "1"
          ports:
            - containerPort: 30010
              name: router-http
            - containerPort: 8100
              name: worker-0
            - containerPort: 8101
              name: worker-1
          resources:
            requests:
              cpu: "32"
              memory: "128Gi"
              dcu-bw1100: "4"
            limits:
              cpu: "64"
              memory: "224Gi"
              dcu-bw1100: "4"
          startupProbe:
            httpGet:
              path: /v1/models
              port: 30010
            periodSeconds: 10
            # 容忍首次无缓存 1200s AITER + Decode 图冷编译；命中缓存后 <90s 即就绪
            failureThreshold: 120
          readinessProbe:
            httpGet:
              path: /v1/models
              port: 30010
            periodSeconds: 10
            timeoutSeconds: 5
          volumeMounts:
            - name: dshm
              mountPath: /dev/shm
            - name: hyhal
              mountPath: /opt/hyhal
              readOnly: true
            - name: model-weights
              mountPath: /models/Qwen4-35B-A3B-channel-w8a8-slimquant
              readOnly: true
            - name: compile-cache
              mountPath: /cache/qwen4_dtk2610
      volumes:
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 64Gi
        - name: hyhal
          hostPath:
            path: /opt/hyhal
            type: Directory
        - name: model-weights
          hostPath:
            path: /data/models/Qwen4-35B-A3B-channel-w8a8-slimquant
            type: Directory
        - name: compile-cache
          hostPath:
            path: /data/nvme_cache/qwen4_dtk2610
            type: DirectoryOrCreate
```

### 4.4 实验结束后零停机合流为双半机 `4 × (TP2+EP2)` 生产池

双半机 A/B 调优锁定冠军参数后，将半机 A 与半机 B 统一对齐至冠军参数，顶层生产网关仅需挂载全部 4 个 Worker 端点（零权重重载）：

```bash
# 同机双半机时 HALF_A_HOST 与 HALF_B_HOST 均为 127.0.0.1；跨机双半机时填对应节点内网地址
HALF_A_HOST="${HALF_A_HOST:-127.0.0.1}"
HALF_B_HOST="${HALF_B_HOST:-127.0.0.1}"
LOCAL_SCHEME="${LOCAL_SCHEME:-http}"

HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
python3 -m sglang_router.launch_router \
  --model-path "$MODEL_DIR" \
  --tokenizer-path "$MODEL_DIR" \
  --policy cache_aware \
  --cache-threshold <WINNER_CACHE_THRESH> \
  --balance-abs-threshold 3 \
  --balance-rel-threshold 1.5 \
  --host 0.0.0.0 \
  --port 8000 \
  --worker-urls \
    "${LOCAL_SCHEME}://${HALF_A_HOST}:8100" "${LOCAL_SCHEME}://${HALF_A_HOST}:8101" \
    "${LOCAL_SCHEME}://${HALF_B_HOST}:8200" "${LOCAL_SCHEME}://${HALF_B_HOST}:8201"
```

---

## 五、 理论与实测校准性能目标、客户端分级契约与上线记分卡

### 5.1 单半机（`2×(TP2+EP2)` · 4 卡）与整机（`4×(TP2+EP2)` · 8 卡）并发阶梯目标表

基于 BW1100 `2.4 TB/s` 唯一专家带宽模型与 [FlitAI 海光 BW 双卡实测曲线](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-hygon-bw-benchmark)（双卡 `W8A8` 无 MTP 单流 `37 tok/s` / 峰值 `3,049 tok/s`；双卡开启 MTP 单流 `63–105 tok/s` / 代码单流最高 `126 tok/s`，`c=8/32/64` 达 `213 / 968 / 1,786 tok/s`）折算至 `64K` 生产长上下文负载如下：

| 负载类型与投机配置 | `C_half = 1` (单流体感) | `C_half = 8` (每实例 `B=4`) | `C_half = 16` (每实例 `B=8`) | `C_half = 32` (满槽 `B=16`) | **合流整机 `4×(TP2+EP2)` 稳态/峰值目标 (`C=24..64`)** |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **代码 / JSON 工具调用 (`64K`, `MTP K=3`, 接受长度 `≥3.0`)** | **`92 ~ 115 tok/s`** (`8.7–10.9 ms`) | **`510 ~ 620 tok/s`** (`12.9–15.7 ms`) | **`1,020 ~ 1,240 tok/s`** (`12.9–15.7 ms`) | **`1,820 ~ 2,180 tok/s`** (`14.7–17.6 ms`) | **`2,400 ~ 4,360 tok/s`**（单卡 **`300 ~ 545 tok/s/card`**） |
| **代码 / 多模态 UI 编程 (`64K`, `MTP K=1` 安全初值, `α≈1.85`)** | `62 ~ 74 tok/s` (`13.5–16.1 ms`) | `430 ~ 510 tok/s` (`15.7–18.6 ms`) | `790 ~ 940 tok/s` (`17.0–20.3 ms`) | `1,380 ~ 1,640 tok/s` (`19.5–23.2 ms`) | **`1,850 ~ 3,280 tok/s`**（单卡 **`231 ~ 410 tok/s/card`**） |
| **开放深度思考 (`64K`, `temp=1.0`, `high`, `MTP K=1/3`)** | `56 ~ 82 tok/s` (`12.2–17.9 ms`) | `360 ~ 460 tok/s` (`17.4–22.2 ms`) | `680 ~ 880 tok/s` (`18.2–23.5 ms`) | `1,220 ~ 1,560 tok/s` (`20.5–26.2 ms`) | **`1,600 ~ 3,120 tok/s`**（单卡 **`200 ~ 390 tok/s/card`**） |
| **对照 1：关闭 MTP 纯 `W8A8` (`K=0`, `64K`)** | `35 ~ 40 tok/s` (`25.0–28.6 ms`) | `260 ~ 300 tok/s` (`26.7–30.8 ms`) | `510 ~ 590 tok/s` (`27.1–31.4 ms`) | `940 ~ 1,120 tok/s` (`28.6–34.0 ms`) | `1,200 ~ 2,240 tok/s`（单卡 `150 ~ 280 tok/s/card`） |
| **对照 2：重构前现网 `3 × TP4` 故障基线** | — | — | — | — | 仅 `46.2–48.4 tok/s/实例`（**`11.6–12.1 tok/s/card`**，`TPOT mean 2,213 ms`） |

> **关键口径区分**：现网日均活跃并发 `22.9` 且输入输出比高达 `66:1`（每输出 1 个 token 伴随 66 个输入 token 预填充），即使在重预填充线上真实流量下，单卡日均有效生成产出亦将从现网 `11.6 tok/s/card` 跃升至 **`≥ 45 ~ 120+ tok/s/card`（纯解码压测峰值达 `300 ~ 545 tok/s/card`）**。

### 5.2 多模态视觉编码与长上下文冷/热首字延迟（TTFT）目标表

依托 `10` 层 QSA 稀疏检索（`2,048` token 预算使超长文注意力复杂度近似线性）+ `83.4%` 前缀缓存命中率 + `--mm-processor-cache-gb 4`：

| 请求输入形态（单 `TP2+EP2` 实例） | 视觉编码耗时 | 首轮 100% 冷启动总 TTFT | 多轮 `83.4%` 前缀热命中 TTFT | 生产 P1 验收绿线 (`TTFT P95`) |
| :--- | :--- | :--- | :--- | :--- |
| **单张 1080p UI 截图 + `4K` 提示词**（共 `~6.5K` tok） | `~0.09 ~ 0.16 s` | `0.26 ~ 0.42 s` | **`0.08 ~ 0.15 s`**（跳过 ViT 重编码） | 冷 `≤ 1.2 s` / 热 `≤ 0.5 s` |
| **4 张 4K 架构图 + `16K` 代码**（共 `~32.4K` tok） | `~0.55 ~ 0.95 s` | `1.25 ~ 1.85 s` | **`0.28 ~ 0.48 s`**（`~4.0×` 提速） | 冷 `≤ 3.5 s` / 热 `≤ 1.2 s` |
| **常规仓库长代码会话（`64K` tok）** | —（或含图 `+0.3s`） | `1.36 ~ 1.75 s` | **`0.23 ~ 0.38 s`**（仅算 `~10.6K` 增量） | 冷 `≤ 4.0 s` / 热 `≤ 1.5 s` |
| **多轮重度 Agent 雪球上下文（`128K` tok）** | —（或含图 `+0.5s`） | `2.72 ~ 3.40 s` | **`0.46 ~ 0.72 s`**（仅算 `~21.2K` 增量） | 冷 `≤ 7.5 s` / 热 `≤ 2.5 s` |
| **极限全仓 + UI 设计稿（`256K` tok）** | `~0.35 ~ 0.65 s` | `5.43 ~ 6.80 s` | **`0.91 ~ 1.45 s`**（仅算 `~42.5K` 增量） | 冷 `≤ 15.0 s` / `ttft_gt_120s == 0` |

### 5.3 网关与客户端调用五项硬契约（含评测解析器防误判规范）

1. **思考分级开关与禁传冲突字段**：
   - 关闭思考统一传 `"chat_template_kwargs": {"enable_thinking": false}`（或顶层 `"reasoning_effort": "none"`）；**严禁在同一请求中同时传 `enable_thinking: false` 与 `reasoning_effort: "high"`**（vLLM `qwen4` 解析器直接判定冲突返回 `HTTP 400`）。
   - 多轮 Agent 会话推荐开启 `"chat_template_kwargs": {"preserve_thinking": false}`（自动剥离历史轮次已完成的思维链文本，防止雪球会话 Prefill 膨胀；注意该字段**不关闭当前轮思考**）。
2. **按业务场景分级传递思考强度与官方双模态采样（防非思考态复读）**：
   - **UI 截图结构提取 / 高频 JSON 工具路由 / 补全**：关闭思考（`enable_thinking: false`）或设低强度，采样切为 **`temperature=0.7, top_p=0.80, top_k=20, presence_penalty=1.5`**（确定性工具抽取可设 `temperature=0.0`），可将 MTP 平均接受长度拉升至 `3.1+ tok/步`；
   - **跨文件架构重构 / 复杂算法与数学推理**：保持默认思考模式（`high`），采样使用官方推荐 **`temperature=1.0, top_p=0.95, top_k=20, presence_penalty=0.0`**，且确保 `max_tokens ≥ 4096–8192`（防止思维链耗尽 `max_tokens` 触发 `empty_content_count`）。
3. **思维链双字段名兼容**：网关、前端与评测器必须同时兼容读取 `message.reasoning_content` 与 `message.reasoning`（不同版本 HCU vLLM 构建存在字段命名差异），正文统一读 `message.content`。
4. **结构化工具调用优先开 `"strict": true`**：自动启用 `qwen4` 原生行级 XML（`<function=NAME>`）的 **XGrammar 结构化标签约束**，100% 保证必填字段与 Schema 合规，且避免全局自由文本强套 `response_format=json_schema` 带来的 `25%–40%` TPOT 损耗。
5. **多模态网关限流与数学/代码评测解析器避坑**：
   - 反向代理（`nginx`）配置 `client_max_body_size 128m;` 并限制单轮最多 `8` 张 4K 图；
   - **评测提取器硬约束**：[FlitAI 海光实测](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-hygon-bw-benchmark)证实，`Qwen4-35B-A3B` 常在 `\boxed{答案}` 之后追加验证段落或 Markdown 汇总数字，若评测脚本使用粗糙的“提取全文最后一个数字”正则，会造成 **`> 20 pp` 的假性掉分**。所有数学与智力评测（含 `builtin-500-v1`）必须优先解析 `\boxed{...}` 与显式答案标记。

---

## 六、 双半机同窗并行 4 波次 OFAT + Wave 5 交叉互换 A/B 调优方案（对接 `InferBench Study`）

依托同机或对称节点的 **半机 A（Socket 0 `:30010`）** 与 **半机 B（Socket 1 `:30020`）**，采用 `InferBench` 原生 `hardware_alignment: matched_node_parallel` + `topology_mode: two_arm_ab`，执行 **“Gate-0 三合一冒烟对齐 + 4 波次单变量（OFAT）擂台赛 + 交叉互换 Finals”**。

### 6.1 Gate-0 前置同参三合一冒烟校验（多模态 + 思考剥离 + `strict` 工具调用）

在启动 Wave 1 异参对比前，先将半机 A（`:30010`）与半机 B（`:30020`）按**完全一致的初始安全参数**（`MTP_TOKENS=1, CHUNK_SIZE=8192, MAX_SEQS=32, GPU_UTIL=0.88, CACHE_THRESH=0.55`）拉起，运行以下零外部依赖的自检脚本（底层使用 `http.client.HTTPConnection` 直连回环端口，天然绕过任何环境变量代理）：

```bash
python3 - << 'PY'
import base64, http.client, io, json, os, time
from PIL import Image, ImageDraw

# 1) 内存动态生成 1920x1080 标准高分 UI 测试图（无需外部图片文件）
img = Image.new("RGB", (1920, 1080), (245, 247, 250))
draw = ImageDraw.Draw(img)
draw.rectangle([120, 120, 1800, 960], outline=(16, 185, 129), width=6)
draw.text((180, 220), "InferBench Qwen4 Gate-0 Probe: TP2+EP2 Multimodal & Tool Gate", fill=(15, 23, 42))
buf = io.BytesIO()
img.save(buf, format="PNG")
b64_png = base64.b64encode(buf.getvalue()).decode("ascii")
img_data_uri = "data:image/png;base64," + b64_png

HOST = os.environ.get("GATE0_HOST", "127.0.0.1")

def post_chat(port: int, payload: dict) -> tuple[dict, float]:
    t0 = time.monotonic()
    conn = http.client.HTTPConnection(HOST, port, timeout=180)
    try:
        conn.request(
            "POST",
            "/v1/chat/completions",
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        assert resp.status == 200, f"Port {port} HTTP {resp.status}: {raw[:300]}"
        return json.loads(raw), time.monotonic() - t0
    finally:
        conn.close()

for port in (30010, 30020):
    # A. 多模态双轮请求 + 视觉 Prefix Cache 加速验证 (关闭思考态)
    dts = []
    for turn in (1, 2):
        body, dt = post_chat(port, {
            "model": "Qwen4-35B-A3B",
            "temperature": 0.0,
            "max_tokens": 256,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": img_data_uri}},
                    {"type": "text", "text": f"识别图中矩形边框颜色与英文标题（第 {turn} 轮），用一行 JSON 返回。"},
                ],
            }],
        })
        msg = body["choices"][0]["message"]
        content = msg.get("content") or ""
        assert content.strip() and "</think>" not in content, f"Port {port} non-thinking leak/empty: {msg}"
        dts.append(dt)
    print(f"[Port :{port}] Multimodal OK | Turn1={dts[0]:.2f}s -> Turn2(Warm)={dts[1]:.2f}s")

    # B. 默认思考态分离验证 (兼容 reasoning_content 与 reasoning 双字段)
    body, dt = post_chat(port, {
        "model": "Qwen4-35B-A3B",
        "temperature": 0.6,
        "max_tokens": 1024,
        "messages": [{"role": "user", "content": "计算 17 * 29 并给出简短结果。"}],
    })
    msg = body["choices"][0]["message"]
    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
    content = msg.get("content") or ""
    assert reasoning.strip() and "493" in content and "</think>" not in content, f"Port {port} thinking split failed: {msg}"
    print(f"[Port :{port}] Thinking Split OK | reasoning_len={len(reasoning)} elapsed={dt:.2f}s")

    # C. XGrammar strict=true 原生工具调用门禁验证
    body, dt = post_chat(port, {
        "model": "Qwen4-35B-A3B",
        "temperature": 0.0,
        "max_tokens": 512,
        "chat_template_kwargs": {"enable_thinking": False},
        "tools": [{
            "type": "function",
            "function": {
                "name": "query_cluster_node",
                "description": "查询指定计算节点的 HBM 水位",
                "strict": True,
                "parameters": {
                    "type": "object",
                    "properties": {"node_name": {"type": "string"}, "metric": {"type": "string", "enum": ["hbm", "temp"]}},
                    "required": ["node_name", "metric"],
                    "additionalProperties": False,
                },
            },
        }],
        "tool_choice": "required",
        "messages": [{"role": "user", "content": "查询 node-01 的 hbm 水位。"}],
    })
    tcalls = body["choices"][0]["message"].get("tool_calls") or []
    assert len(tcalls) == 1 and tcalls[0]["function"]["name"] == "query_cluster_node", f"Port {port} tool_call failed: {tcalls}"
    args = json.loads(tcalls[0]["function"]["arguments"])
    assert args.get("metric") == "hbm", f"Port {port} strict schema args mismatch: {args}"
    print(f"[Port :{port}] Strict ToolCall OK | args={args} elapsed={dt:.2f}s")
PY
```

随后对 `:30010` 与 `:30020` 同窗运行一次 `baseline_smoke`，确认双半机同参吞吐与 TTFT 底噪 **`≤ 3.0%`**，并在 Control 半机完成一次 `builtin-500-v1` 准入核验（锚点基线 `456/500 = 91.2%`）。

### 6.2 四波次双半机同窗并行 OFAT 调优矩阵

每一波严格只改变 **1 个正交变量**，固定 `replicates: 3`（自动生成 Bootstrap 95% 置信区间）、`steady_state_window_mode: trim_pct (0.15)` 与 `prompt_length_calibration: auto`：

| 波次 | 半机 A (`:30010` Control) | 半机 B (`:30020` Challenger) | 核心评测负载（`InferBench` 原子 + 多模态探针） | 胜出晋级判据（P0 全绿前提下） |
| :--- | :--- | :--- | :--- | :--- |
| **Wave 1** MTP 投机步长拐点寻优 | `MTP_TOKENS=1` (`index_share=true, chunk=8192, seqs=32, util=0.88, router=0.55`) | **`MTP_TOKENS=3`** (其余完全一致，严格单变量 OFAT) | `tool_call_structured_gate`, `spec_decode_code_edit`, `goodput_concurrency_sweep` (`C_half=2..32`), `reasoning_cot_asymmetric` | 在 `C_half = 8..16`（对应整机 `C = 16..32`）下，若 `K=3` 实测总接受长度 `≥ 2.8 tok/步` 且 `goodput_tok_s_per_gpu` 净增 `≥ +10%`、`s2b_tpot_p95_ms ≤ 35 ms` 则 `K=3` 晋级；否则锁定 `K=1` |
| **Wave 2** `66:1` 重预填充混批防抖 | Wave 1 胜者 + `CHUNK_SIZE=8192` | Wave 1 胜者 + **`CHUNK_SIZE=4096`** | `prefill_decode_interference`, `context_length_ladder`, `prefix_cold_warm_pair` + 后台解码混入 `128K` / 4 图冷请求 | 混批解码 `s2b_tpot_p95_ms` 改善超 `20%`（彻底消除 `TPOT mean >> P95` 右偏毛刺），且 `128K/256K` 冷 `ttft_p95` 退化不超过 `10%` 则 `4096` 晋级 |
| **Wave 3** 多模态水位与并发槽寻优 | Wave 2 胜者 + `MAX_SEQS=32, GPU_UTIL=0.88` | Wave 2 胜者 + **`MAX_SEQS=48, GPU_UTIL=0.90`** | `slo_knee_point_finder`, `goodput_concurrency_sweep`, `kv_cache_eviction_thrash`, `heavy_tail_trace_replay` + 并发 4×4K 大图冲击 | 并发大图冲击下严格满足 `hbm_peak_pct ≤ 92.0%`、零 OOM、`retracted_delta == 0`（`eviction_thrash` 除外）且 SLO 拐点 Goodput 更高者晋级（触碰 92% 红线则退守 `0.88 / 32`） |
| **Wave 4** 亲和路由阈值与互换封板 | Wave 3 胜者 + `CACHE_THRESH=0.55` | Wave 3 胜者 + **`CACHE_THRESH=0.40`** | `router_session_affinity_kv`, `coding_multiturn_session` (`snowball`), `rag_shared_knowledge_qa`, `soak_endurance_stability` | 取多轮热缓存命中率（`≥ 85%`）与雪球会话 TTFT P95 更优者；随后执行 **半机 A/B 交叉互换复测**（偏差 `≤ 5%`）、30 分钟 `S4` 浸泡与 `builtin-500-v1`（`≥ 90.0%`）终审封板 |

### 6.3 控制面单机双半机防锁适配与 Schema 校验通过的 Study YAML

**重要工程避坑（单机双半机 `matched_node_parallel` 租约互斥保护）**：
当半机 A（`:30010`, `NUMA 0`）与半机 B（`:30020`, `NUMA 1`）部署在**同一台 8 卡物理主机**时，`InferBench` 控制面在 `hardware_alignment: matched_node_parallel` 下调用 `acquire_leases_atomic` 会对每个 Arm 绑定的 `node_id` 加独占锁。因此在 `/v1/services` 注册同机双半机端点时，务必将逻辑节点名拆分为 **`<host>-numa0`** 与 **`<host>-numa1`**（各自声明 `gpu_count: 4`），即可零冲突并发执行双臂同窗压测。

#### Wave 1 规范 Study 定义 (`studies/wave1_mtp_k1_vs_k3.yaml`)

```yaml
name: "qwen4-35b-a3b-mm-halfnode-tp2ep2-w1-mtp-k1-vs-k3"
description: "多模态常驻 (SlimQuant W8A8, PLE 驻 HBM3, util=0.88) 双半机 2×(TP2+EP2) 同窗对比 MTP K=1 vs K=3"
topology_mode: two_arm_ab
default_switch_mode: manual_gate
hardware_alignment: matched_node_parallel
common_invariants:
  model: "Qwen4-35B-A3B"
  quantization: "SlimQuant-INT8-W8A8"
  ple_cpu_offload: false
  use_replayssm: true
  temperature: 0.0
suite_spec:
  atoms:
    - "tool_call_structured_gate"
    - "spec_decode_code_edit"
    - "goodput_concurrency_sweep"
    - "coding_multiturn_session"
    - "reasoning_cot_asymmetric"
  ignore_eos_perf: true
  max_tokens_by_atom:
    spec_decode_code_edit: 1024
    goodput_concurrency_sweep: 1024
    coding_multiturn_session: 1536
    reasoning_cot_asymmetric: 2048
  rounds_by_atom:
    coding_multiturn_session: 4
  replicates: 3
  warmup_requests: 8
  prompt_seed: 20270101
  telemetry_t1_enabled: true
  telemetry_interval_sec: 5
  steady_state_window_mode: trim_pct
  steady_state_trim_pct: 0.15
  prompt_length_calibration: auto
  context_growth_mode: snowball
  execution_policy:
    cache_cleanup_mode: between_atoms
guardrail_policy:
  p0_safety_floor:
    error_count_max: 0
    retracted_delta_max: 0
    ttft_gt_120s_count_max: 0
    hbm_peak_pct_max: 92.0
    ram_peak_pct_max: 85.0
  p0_quality_gates:
    tag_leak_count_max: 0
    ufffd_count_max: 0
    empty_content_count_max: 0
  p1_slo_targets:
    s2b_tpot_p95_ms: {green_max: 35.0, yellow_max: 45.0}
    s2b_hot_cache_hit_rate: {green_min: 0.90, yellow_min: 0.85}
    s3_short_ttft_p95_regression_pct: {green_max: 20.0, yellow_max: 20.0}
  noise_floor_pct: 3.0
  expected_retractions: false
comparability_policy:
  require_same_suite_checksum: true
  require_same_hardware_class_fingerprint: true
  forbid_mixed_semantic_scope: true
  finals_max_window_hours: 24
pareto_axes:
  - {metric: goodput_tok_s_per_gpu, direction: maximize, unit: tok/s/gpu}
  - {metric: s2b_tpot_p95_ms, direction: minimize, slo_threshold: 35.0, unit: ms}
tracks:
  - name: "wave1-qwen4-mtp-steps"
    track_kind: "exploration"
    waves:
      - wave_no: 1
        name: "Wave 1: Qwen4 ReplaySSM MTP K=1 vs K=3 (with Indexer Share)"
        arms:
          - label: "W1-A0-mtp1"
            role: "control"
            service_id: "<service-id-half-a>"
            engine: "vllm"
            cli_params:
              tensor_parallel_size: 2
              enable_expert_parallel: true
              moe_backend: "aiter"
              kv_cache_dtype: "fp8_e4m3"
              num_speculative_tokens: 1
              index_share_for_mtp_iteration: true
              max_num_batched_tokens: 8192
              max_num_seqs: 32
              gpu_memory_utilization: 0.88
            effective_server_info:
              ple_cpu_offload: false
              use_replayssm: true
              router_cache_threshold: 0.55
            purpose: "中低并发专家带宽安全基线 (ReplaySSM MTP K=1)"
          - label: "W1-B1-mtp3"
            role: "challenger"
            parent_label: "W1-A0-mtp1"
            service_id: "<service-id-half-b>"
            engine: "vllm"
            cli_params:
              tensor_parallel_size: 2
              enable_expert_parallel: true
              moe_backend: "aiter"
              kv_cache_dtype: "fp8_e4m3"
              num_speculative_tokens: 3
              index_share_for_mtp_iteration: true
              max_num_batched_tokens: 8192
              max_num_seqs: 32
              gpu_memory_utilization: 0.88
            effective_server_info:
              ple_cpu_offload: false
              use_replayssm: true
              router_cache_threshold: 0.55
            purpose: "3 步 MTP + Indexer 迭代共享高吞吐挑战臂"
```

#### Wave 2 ~ Wave 4 关键 `arms` 与 `atoms` 演进模板

- **Wave 2（`wave2_qwen4_chunk8192_vs_4096.yaml`）**：
  - `suite_spec.atoms`：`["prefill_decode_interference", "context_length_ladder", "prefix_cold_warm_pair", "coding_multiturn_session"]`
  - `W2-A0-chunk8k`（`<service-id-half-a>`）：继承 Wave 1 胜出 `num_speculative_tokens`（`1` 或 `3`），`max_num_batched_tokens: 8192`
  - `W2-B1-chunk4k`（`<service-id-half-b>`）：`max_num_batched_tokens: 4096`
- **Wave 3（`wave3_qwen4_seqs32_vs_48.yaml`）**：
  - `suite_spec.atoms`：`["slo_knee_point_finder", "goodput_concurrency_sweep", "kv_cache_eviction_thrash", "heavy_tail_trace_replay"]`
  - `guardrail_policy.expected_retractions`：设为 `null`（让 `kv_cache_eviction_thrash` 自动识别为有意淘汰探针而不误触发 P0 熔断，其余原子仍严格执行 `retracted_delta == 0`）
  - `W3-A0-seqs32`（`<service-id-half-a>`）：`max_num_seqs: 32, gpu_memory_utilization: 0.88`
  - `W3-B1-seqs48`（`<service-id-half-b>`）：`max_num_seqs: 48, gpu_memory_utilization: 0.90`
- **Wave 4（`wave4_qwen4_router055_vs_040.yaml`）**：
  - `suite_spec.atoms`：`["router_session_affinity_kv", "coding_multiturn_session", "rag_shared_knowledge_qa", "soak_endurance_stability"]`
  - `W4-A0-r055` vs `W4-B1-r040`：在 `effective_server_info.router_cache_threshold` 中显式标记 `0.55` vs `0.40` 以区分同参 Worker 服务投影指纹。

### 6.4 `InferBench` 标准操作闭环命令（CLI / HTTP API 双轨）

```bash
# 1) 同步服务并确认半机 A (:30010 -> <host>-numa0) 与半机 B (:30020 -> <host>-numa1) 已就绪
curl -fsS -X POST -H "X-Cluster-Token: $TOKEN" "$INFERBENCH_CONTROL_URL/v1/services/sync"
curl -fsS -H "X-Cluster-Token: $TOKEN" "$INFERBENCH_CONTROL_URL/v1/services"

# 2) 创建 Study 草稿并执行领域 Schema 与静态规则校验
inferbench study create -f wave1_qwen4_mtp_k1_vs_k3.yaml --validate

# 3) 对双臂执行只读 Gate-0 Preflight Dry-Run
inferbench study preflight --study <STUDY_ID> --arm W1-A0-mtp1 --dry-run
inferbench study preflight --study <STUDY_ID> --arm W1-B1-mtp3 --dry-run

# 4) 人工确认后启动同窗并发发压
inferbench study confirm --study <STUDY_ID>
inferbench study resume --study <STUDY_ID> --manual-confirm

# 5) 导出 Bootstrap 95% CI 与 Pareto 前沿 HTML 记分卡及离线镜像包
inferbench study scorecard --study <STUDY_ID> --format html --out qwen4_wave1_scorecard.html
curl -fsS -X POST -H "X-Cluster-Token: $TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  -d '{"mode":"studies","study_ids":["<STUDY_ID>"]}' \
  "$INFERBENCH_CONTROL_URL/v1/mirrors/export"
```

---

## 七、 全链路落地障碍审计、双版本兼容与单变量秒级逃生表

### 7.1 六大现场高频障碍机理审计与工程根治闭环

| 障碍编号与现场表征 | 底层根因与源码/运行时机理 | 已固化的工程根治措施 |
| :--- | :--- | :--- |
| **1. 首次拉起卡在编译阶段 `11 ~ 19 分钟` 被 K8s 误杀重启** | `SlimQuant W8A8` 启用 `AITER` MoE + `BoltOPs` QSA + `FULL_DECODE_ONLY` 多桶 HIP Graph，首次冷启动需串行完成 LLVM 22 / Triton JIT 编译（[FlitAI 实测 11–19 分钟](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-hygon-bw-benchmark)） | K8s `startupProbe` 放宽至 `120 × 10s = 1200s`，并强制挂载宿主机 NVMe `/cache/qwen4_dtk2610` 持久化 `VLLM_CACHE_ROOT` / `TRITON_CACHE_DIR` / `TORCHINDUCTOR_CACHE_DIR`，二次启动 `< 90s` |
| **2. 内网断网下 `sglang-router` 启动后 `/health` 假死 120s** | `sglang-router v0.3.2+` 后台默认调用 `submit_tokenizer_job` 尝试连外网拉取分词器（[sglang#29764](https://github.com/sgl-project/sglang/issues/29764)），内网超时重试占满 Tokio 工作线程 | 启动脚本强制注入 `--model-path "$MODEL_DIR" --tokenizer-path "$MODEL_DIR"` + `HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1` + `unset http_proxy https_proxy` |
| **3. 容器内 `Open mkfd failed` 或 `hy-smi` 功耗/显存遥测缺失** | 宿主机内核驱动低于 `rock-6.4.2-V2.1.0`，或 Docker/K8s 仅透传了 `/dev/kfd` 与 `/dev/dri` 而漏传 `/dev/mkfd` 字符设备；或误挂载宿主机旧 `/opt/dtk` | 上机前跑 S0 预检确认 `dtk2610_ready == True`；容器严禁挂 `/opt/dtk`，必传 `--device=/dev/mkfd` 并通过 `bash -lc` 加载 `/etc/profile.d/vendor.sh` |
| **4. 海光 Wave64 / Rust Frontend 偶发分词或结构化约束异常** | 上游新引入的 `VLLM_USE_RUST_FRONTEND=1`（[vLLM Qwen4 Recipe](https://recipes.vllm.ai/Qwen/Qwen4-35B-A3B)）在部分定制分词请求或特殊多模态 payload 下若与 HCU 插件版本不匹配会抛前端异常；旧版语法掩码若按 Warp32 算线程块会在 BW1100（Wave64）越界 | 启动脚本暴露 `USE_RUST_FE=0` 一键切回成熟 Python Frontend；使用 `DTK 26.10` 官方 `vllm:0.33.0` / `vllm-plugin-das 0.36.0` 已适配 Wave64 的 XGrammar 内核 |
| **5. 存量节点暂驻 `vllm:0.28.1-dtk2610` 报未知 CLI 参数** | `--use-replayssm`、`--attention-config.indexer_kv_dtype fp8` 与 `index_share_for_mtp_iteration` 为 `0.33.0+ / vllm-plugin-das 0.36.0` 新增特性；部分早期 `0.28.1` 镜像投机名注册为 `qwen4_exp_mtp` | 启动脚本内置无侵入兼容开关：`COMPAT_VLLM_028=1 MTP_METHOD=qwen4_exp_mtp ./start_qwen4_bw1100_4xtp2ep2.sh`，无需手改脚本即可在旧镜像先行完成 `4×(TP2+EP2)` 拓扑切换 |
| **6. 请求返回 `HTTP 400` 或非思考模式长输出末尾循环复读** | 客户端同时传了 `enable_thinking: false` 与 `reasoning_effort: "high"`；或关闭思考后仍沿用思考态 `temperature=1.0, presence_penalty=0.0` | 网关统一收敛思考控制入口（禁传冲突双字段），并在非思考路由分支自动注入 `temperature=0.7, top_p=0.80, presence_penalty=1.5` |

### 7.2 现场异常单变量秒级逃生速查表

| 现场观测异常信号 | 第一顺位单变量秒级逃生动作（无需重编镜像） |
| :--- | :--- |
| 首请求在 MTP 验证阶段挂死或报图捕获异常 | 以 **`STAGE1_NO_MTP=1 ./start_qwen4_bw1100_4xtp2ep2.sh`** 重启隔离 MTP；确认主模型正常后，排查 `MTP_INDEX_SHARE=0` 或将 `decode_cudagraph_capture_request_sizes` 收敛至 `[1,2,4,8,16]` |
| 多模态高分多图压测触碰 `hbm_peak_pct > 92.0%` | 将 **`GPU_UTIL=0.85 MAX_SEQS=24`** 下调 3 个百分点，立即腾出额外 `4.32 GiB/卡` 非静态 ViT 激活余量 |
| Rust 前端高并发下出现偶发 `500` 分词/请求反序列化错误 | 设 **`USE_RUST_FE=0`**（即 `VLLM_USE_RUST_FRONTEND=0`）秒级回退至稳定 Python Frontend |
| `66:1` 极端长文洪峰期间热解码 `s2b_tpot_p95_ms > 40 ms` | 将 **`CHUNK_SIZE=4096`** 减半，将单步混批预填充阻塞时长再砍半 |
| 任一 P0 门禁在生产灰度期越线 | 直接从顶层 `sglang-router` 摘除对应半机 Worker 端口（`10 秒`内流量平滑切回保留半机），零中断回滚 |

### 7.3 P0 / P1 上线放行总门禁

- **P0 一票否决安全与防降智底线**：`error_count == 0`、`retracted_delta == 0`（零请求抢占回退）、`/opt/hyhal/bin/hy-smi` 单卡 HBM 峰值 **`≤ 92.0%`**、宿主机 `ram_peak_pct ≤ 85.0%` 且新增 `cgroup OOM == 0`、`tag_leak_count == 0`（零 `</think>` 泄漏）、`empty_content_count == 0`、`ufffd_count == 0`、Gate-0 多模态双轮 + `tool_call_structured_gate` `100%` 通过、`builtin-500-v1` 准确率 **`≥ 90.0%`**（相对 `91.2%` 锚点回退不超过 `1.2 pp`）。
- **P1 生产性能验收目标（对比重构前现网 `3 × TP4`）**：
  - 单卡线上有效输出效率：从 `11.55–12.10 tok/s/card` 提升至 **`≥ 45–120+ tok/s/card`**（纯解码稳态压测峰值 **`300–545 tok/s/card`**）；
  - 生产滑窗 `TTFT P95`：从 `115.8–119.7 s` 压降至 **`< 15.0 s`**（`64K` 热命中 **`< 1.5 s`**）；
  - 热解码 `TPOT P95`：从 `390–483 ms`（均值 `2,213 ms`）压降至 **绿线 `≤ 35.0 ms` / 黄线 `≤ 45.0 ms`**（彻底根除均值反超 P95 的长尾冻结）。

---

## 八、 参考资料与上游/仓内证据索引

1. 上游官方配方与模型规格 — [vLLM Recipes: Qwen/Qwen4-35B-A3B (`#77136` BW1100 144GB & Rust Frontend / MTP Index Share)](https://recipes.vllm.ai/Qwen/Qwen4-35B-A3B) · [SGLang Cookbook: Qwen4-35B-A3B](https://lmsysorg.mintlify.app/cookbook/autoregressive/Qwen/Qwen4-35B-A3B) · [Hugging Face: Qwen/Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B)
2. 海光官方插件与量化权重 — [HYGON-AI/vllm-plugin-das (`0.36.0` & `#820` PLE 同机共享 + ReplaySSM)](https://github.com/HYGON-AI/vllm-plugin-das) · [ModelScope: hygon/Qwen4-35B-A3B-channel-w8a8-slimquant](https://www.modelscope.cn/models/hygon/Qwen4-35B-A3B-channel-w8a8-slimquant) · [ModelScope: hygon/Qwen4-35B-A3B-Channel-w8a8-fp8-compressed-tensors](https://www.modelscope.cn/models/hygon/Qwen4-35B-A3B-Channel-w8a8-fp8-compressed-tensors) · [ModelScope: hygon/Qwen4-35B-A3B-Channel-w4a8-compressed-tensors](https://www.modelscope.cn/models/hygon/Qwen4-35B-A3B-Channel-w4a8-compressed-tensors)
3. 独立实测横评与上游缺陷索引 — [FlitAI GPUWorks: 海光 BW 部署 Qwen4-35B-A3B 多引擎与量化实测（冷编译时长 / MTP 并发上限 / LaTeX 评分陷阱）](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-hygon-bw-benchmark) · [FlitAI GPUWorks: 两卡海光 BW1000 Qwen4-35B-A3B + DFlash-2 极速档与容器运行时对比实测](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-bw1000-optimization) · [Runcrate: Qwen4-35B-A3B vLLM vs SGLang 96-Run Benchmark](https://www.runcrate.ai/blog/qwen4-35b-a3b-vllm-vs-sglang-benchmark) · [`sglang-router v0.3.2` 离线 Tokenizer 120s 阻塞排查 (`sglang#29764`)](https://github.com/sgl-project/sglang/issues/29764)
4. 仓库内关联标准方案 — [配套离线工程包与 Wave 1–5 Study 套件 (`specs/0101-qwen4-35b-a3b-bw1100-tp2ep2/`)](./specs/0101-qwen4-35b-a3b-bw1100-tp2ep2/README.md) · [海光 BW1100 集群 DTK 26.10 分阶段升级详细实施方案 (`0101`)](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) · [Muse-Glimmer-1.5-30B 半机黄金架构与双臂 A/B 完整方案 (`0101`)](./0101-muse-glimmer-1.5-30b-bw1100-tp2-multimodal-plan-2027-01-01.md) · [DeepSeek-V4/V4.1-Flash 对比总纲 (`0102`)](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md)（[V4 独立方案 `0102a`](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md) · [V4.1 独立方案 `0102b`](./0102b-deepseek-v4.1-flash-1214-bw1100-best-practice-plan-2027-01-02.md)） · [内网模型统一 500 题智力测试基线 (`intel-baseline.md`)](./intel-baseline.md) · [DeepSeek-V4.1-Flash BW1100 历史部署方案 (`1223`)](./1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md)
