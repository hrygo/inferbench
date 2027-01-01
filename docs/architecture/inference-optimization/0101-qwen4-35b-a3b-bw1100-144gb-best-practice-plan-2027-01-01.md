# 海光 BW1100（8×144GB）部署 Qwen4-35B-A3B 唯一锁定最佳投产与验收方案

> **版本**：`v1.0-final` ｜ **日期**：2027-01-01 ｜ **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ`，整机 `1,152.0 GiB`，双 NUMA Socket × 4 卡，机内 `HSW` 8×8 1-hop 专用全互联）
> **锁定引擎与插件栈**：海光 DCU `vLLM 0.33.0-ubuntu22.04-dtk2610-py3.12`（或集成 `HYGON-AI/vllm-plugin-das 0.36.0` 的 DTK `26.10` 镜像，宿主机驱动 `rock-6.4.2-V2.1.0+`）+ 顶层 `sglang-router (--policy cache_aware --cache-threshold 0.55)`
> **锁定唯一权重**：`hygon/Qwen4-35B-A3B-channel-w8a8-slimquant`（`SlimQuant INT8 W8A8`，`AITER` MoE + `BoltOPs` QSA + `FLASH_ATTN`）
> **锁定唯一拓扑**：单机 **`4 × (TP=2 + EP=2)` 对称双 NUMA 四实例** + **`--engram-config '{"cpu_offload":false}'`（20.5B PLE 静态表常驻 144GB HBM3）** + **`--use-replayssm` 内置 MTP**

---

## 一、 执行摘要：终局架构裁决（一表钉死）

针对现网真实生产流量特征（24 小时 `~275M Prompt : ~4.1M Gen ≈ 66:1` 重预填充比例、`83.4%` 前缀缓存命中率、日均活跃并发 `22.9`、上下文 `64K–256K`）及宿主机当前客观约束（历史累计 `67` 次容器 `cgroup OOM`、离峰维护前 49 个 PCIe 桥仍处于 `ACS+` 且未配 `iommu=pt`），经引擎栈、量化精度、并行几何与 Roofline 带宽交叉淘汰推演，**唯一锁定最佳投产方案**如下：

| 决策维度 | 唯一锁定配置 | 核心定量依据与被淘汰路线证伪 |
| :--- | :--- | :--- |
| **推理引擎与路由层** | **HCU `vLLM 0.33.0+ / vllm-plugin-das 0.36.0`**（DTK `26.10`）+ 顶层 **`sglang-router (cache_aware 0.55)`** | 淘汰 `sglang-das` 作为当前主生产栈：① 海光 Cookbook `PR #816`（`sglang/qwen4-35b-a3b`）尚未合入，上游存在混批 `QSA prefix_lens % 4 == 0` 断言崩溃（`sglang#55772`）；② ROCm 同族（MI300X）96 组实测 `vLLM 0.36 (AITER)` 在 `4K/512 c=64` 吞吐胜 SGLang **`+85.7%`**（`2,713.6` vs `1,461.2 tok/s`）、`TTFT p50` 快 **`5.7×–10.3×`**；③ 海光 `vllm-plugin-das #820` 已合入 `0.36 ReplaySSM`，避免旧版 SGLang 开 MTP 后并发上限从 `174` 暴跌至 `34` |
| **模型权重与精度** | **`hygon/Qwen4-35B-A3B-channel-w8a8-slimquant`**（`SlimQuant INT8 W8A8`） | 海光 BW 实测 **INT8 矩阵乘算力是 BF16 的 `2.4×`**；该权重走 `AITER` MoE 后端，官方评测 `HumanEval 95.33%`（仅差母模型 `-0.40 pp`）、`MATH-500 94.53% (+0.13 pp)`、`GSM8K 96.00% (0.00 pp)`，显著优于走 `triton` 后端且 `HumanEval` 掉点 `-2.44 pp`（`93.90%`）的 `Channel-w8a8-fp8-compressed-tensors`；`FlagOS BF16` 因长文 Prefill 极慢且开 MTP 反向降速被排除 |
| **并行拓扑（单机 8 卡）** | **`4 × (TP=2 + EP=2)` 对称双 NUMA 四实例**（Socket 0: `0,1` & `2,3`；Socket 1: `4,5` & `6,7`） | 精准命中模型几何奇点：10 层 QSA 恰有 **`2` 个 KV Head** → `TP=2` 每卡 1 头**零复制**（消除现网 `TP=4` 的 `2×` KV/`4×` Indexer 复制）；`EP=2` 每卡承载 `128` 个**完整 `2048×512` 宽度**专家（不切碎小矩阵）；双卡 `1-hop HSW` 并行使 `64K–256K` 冷启/未命中 TTFT 较 `8×TP1` 快 **`~45%`**，且单池深度达 `8×TP1` 的 `2.2×+`；淘汰未开 `iommu=pt` 前浪费半机解码卡且撞 DMA 锁的单机 `1P1D Mooncake` |
| **20.5B PLE 表位置** | **`--engram-config '{"cpu_offload":false}'`（常驻 144GB HBM3）** | 释放 `144GB` 大显存专属红利：主干+MTP 在 `TP2+EP2` 下仅 `~19.0 GiB/卡`，即使整张 `20.5B` INT8 PLE 表常驻显存，单卡总权重仅 `28.6–38.1 GiB`（`<27%`），单 `TP2` 实例仍净留 **`164–183 GiB` KV 池（`1,660 万–1,860 万` FP8 KV tokens）**；宿主机 PLE 内存立降为 **`0 GiB`**，根治 `67` 次 `cgroup OOM` 与 PCIe `ACS+` 查表瓶颈 |
| **投机解码与防冻结** | **`--use-replayssm` + 内置 MTP（初设 `K=1`，接受长度 `≥2.8` 升 `K=3`）+ `chunk=8192`** | `chunked_prefill (8192)` 消除长文阻塞导致的现网 `TPOT 均值 2,213 ms` 多秒级冻结；`ReplaySSM` 将每槽位 `61.41 MiB` GDN 状态限制为单份；按 `E=256` 专家带宽放大定律，在单实例日均 `~6` 并发下以 `K=1` 安全起步，实测接受长度达标后切 `K=3` |

---

## 二、 现网 `3 × TP4` 故障根因解剖与底层张量几何基线

### 2.1 现网遥测病灶还原

在重构前，线上 `Qwen4-35B-A3B` 采用 `3 × TP4`（vLLM，`max_model_len=262144`，`gpu_memory_utilization=0.95`）运行，暴露四大异常指标：
1. **单卡效率全集群垫底**：4 卡实例总输出仅 `46.2–48.4 tok/s`（折合 **`11.55–12.10 tok/s/card`**，仅为同集群 `DeepSeek-V4-Flash` 的 `44%`），白天算力饱和度却高达 `92.1%`，而 KV 峰值仅用掉 `22.9%–26.1%`（`74%` 显存闲置）。
2. **极端右偏长尾冻结**：`TPOT P95 = 390–483 ms`，但 **`TPOT 均值` 高达 `2,213–2,303 ms`（均值反超 P95 达 `4.6×`）**，滑窗 `TTFT P95` 触顶 `119.7–156.0 s`。
3. **宿主机高频 OOMKill**：两台承载节点累计记录 **`67` 次宿主机 `cgroup OOM`（`7 + 60`）**。

### 2.2 `Qwen4-35B-A3B` 精确张量几何与缓存字节数学公式

核对上游 `config.json` 与模型卡定义，底层结构由 `40` 层组成（`10 × [3 × Gated DeltaNet + 1 × Qwen Sparse Attention]`）：
- **MoE 专家层（40 层）**：每层 `256` 个路由专家（`top-8` 激活）+ `1` 个共享专家，`hidden_size = 2048`，**`moe_intermediate_size = 512`**（单专家权重矩阵极窄）。
- **QSA 稀疏注意力层（仅 10 层持 KV Cache）**：`16` 个 Query 头 / **`2` 个 KV 头**（`head_dim = 256`，RoPE `64`），配套 MQA Indexer（`4` Query 头 / **`1` 共享 Key 头**，`head_dim = 128`，压缩块比 `4`，检索预算 `512` 块 = `2,048` tokens）。
- **GDN 线性注意力层（30 层持固定槽位状态）**：`32` 个 Value 头 / `16` 个 QK 头（`head_dim = 128`，短卷积核 `k = 4`）。
- **附加模块**：第 2 层 `10,000,000` 词条 N-gram（PLE）静态嵌入表（`20.48B` 参数，BF16 `41.0 GB` / FP8 或 INT8 `~20.5 GB`）+ 1 层多步训练 `MTP` 模块（`~2B` 参数）+ 视觉编码塔。

由此推导出单序列精确显存消耗率（二进制 `1 GiB = 1024^3 Bytes`）：

| 缓存 / 状态科目 | 精确几何计算式 | `BF16` 口径 | `fp8_e4m3` + `fp8` Indexer（锁定） | 工程含义 |
| :--- | :--- | ---: | ---: | :--- |
| **10 层 QSA 主 KV Cache** | `10 × 2(K,V) × 2_kv × 256` = `10,240 elem/tok` | `20,480 B/tok` (`20.00 KiB`) | **`10,240 B/tok` (`10.00 KiB`)** | `256K` 满序列仅 **`2.50 GiB`** |
| **10 层 QSA 压缩 Indexer** | `10 × (1 × 128) / 4` = `320 elem/tok` | `640 B/tok` (`0.625 KiB`) | **`320 B/tok` (`0.3125 KiB`)** | `256K` 满序列仅 **`0.078 GiB`** |
| **合计每 Token KV 增量** | 主 KV + 压缩 Indexer | `21,120 B/tok` (`20.625 KiB`) | **`10,560 B/tok` (`10.3125 KiB`)** | `64K` 仅 **`0.64 GiB`**；`256K` 仅 **`2.58 GiB`** |
| **30 层 GDN 循环矩阵状态** | `30 × 32_V × 128 × 128` (`FP32` 累加) | **`60.00 MiB / 并发槽`** | **`60.00 MiB / 并发槽`** | 状态与序列长度无关，仅取决于并发槽数 |
| **30 层 GDN 短卷积状态** | `30 × (16+16+32) × 128 × 3` (`BF16`) | **`1.41 MiB / 并发槽`** | **`1.41 MiB / 并发槽`** | 合计单槽固定状态 **`61.41 MiB`** |

**四大故障机理闭环解释**：
1. **`TP=4` 双重几何灾难**：QSA 仅 `2` 个 KV 头，`TP=4` 迫使每对卡物理复制同一份 KV 头（`2×` 冗余）与 `1` 头 Indexer（`4×` 冗余）；同时把本就只有 `512` 维的专家矩阵横切成 `128` 列，单卡 GEMM 算术强度崩塌，72 个 CU 大部分时间阻塞在每层 80+ 次跨卡 AllReduce 上。
2. **`TPOT 均值 2,213 ms` 根因**：重预填充（`66:1`）下未做合理 `chunked_prefill` 切块，单条 `64K–256K` 冷请求连续阻塞解码步数秒；且 `0.95` 静态显存水位挤压了 `61.41 MiB/槽` 的 GDN `FP32` 状态与采样临时工作区，触发状态槽位驱逐后必须从头重算整段前缀。
3. **`67` 次 `cgroup OOM` 根因**：默认开启 `cpu_offload=true` 且未共享内存时，每个实例在宿主机各自驻留 `20.5–41 GB` PLE 表，叠加多进程分词与运行时开销直接击穿容器 `memory.limits`。

---

## 三、 四维定量淘汰推演与翻转边界

### 3.1 四套 `8 × 144GB` 并行架构定量对比

按 BW1100 单卡峰值 `354 TFLOPS`（`45%` 有效 MFU ≈ `159 TFLOPS/卡`）、带宽 `2.4 TB/s`（平衡点 `147.5 FLOPs/Byte`）与现网 `83.4%` 前缀命中率建模：

| 评估维度 | 🏆 **锁定方案：`4 × (TP2+EP2)` (PLE 驻 HBM)** | 备选 A：`8 × TP1` 单卡八副本 | 备选 B：`2×(DP4+EP4)` / `DP8+EP8` | 备选 C：单机 `2P2D` Mooncake 分离 |
| :--- | :--- | :--- | :--- | :--- |
| **QSA KV 头与专家排布** | **每卡 1 个 KV 头（零复制）+ 128 个完整 `512` 维专家/卡** | 每卡 2 头 + 256 专家全驻 | 单请求注意力不跨卡分摊，跨 Socket `AllToAll` 重 | Prefill 池仅剩 4 张卡，总预填充算力减半 |
| **单实例净 KV 池 (`util=0.88`)** | **`164–183 GiB`（`1,660 万–1,860 万` tok ≈ `65×256K`）** | `~75–85 GiB`（8 个孤岛池，共享前缀重复缓存且易淘汰） | 单 Rank `~98–105 GiB`，GDN 槽位按 DP 重复占用 | P/D 两侧重复缓存或频繁跨池拷贝 |
| **`64K` 冷启 / `17%` 未命中 TTFT** | **`~1.36 s` 冷 / `~0.23 s` 热增量（快 `~45%`）** | `~2.47 s` 冷 / `~0.41 s` 热增量 | 同 `TP1`（`~2.47 s` 冷），无单请求首字加速 | `83.4%` 命中请求反而多付跨池 KV+GDN 传输税 |
| **`256K` 冷启 / `17%` 未命中 TTFT** | **`~5.43 s` 冷 / `~0.91 s` 热增量（快 `~45%`）** | `~9.87 s` 冷 / `~1.66 s` 热增量 | 同 `TP1`（`~9.87 s` 冷） | 256K 状态跨池传输在未开 `iommu=pt` 时极易抖动 |
| **宿主机内存与 `PCIe ACS+` 免疫** | **主机 PLE 内存 `0 GiB`；卡间纯走同 Socket `1-hop HSW`** | 驻卡则 KV 池小；卸载则 8 份抢 PCIe | 跨 NUMA Socket 集合通信受尾延迟拖累 | **高风险**：Mooncake 引擎直撞 49 桥 `ACS+` 页表锁 |
| **单机容灾粒度** | 4 个物理隔离实例（单实例维护保留 `75%` 容量） | 8 个独立实例（保留 `87.5%`） | 单实例故障损失 `50%–100%` | P 或 D 池异常均影响整链路 |

### 3.2 MTP 投机步长（`K=1` vs `K=3`）在 BW1100 上的带宽放大拐点

`Qwen4-35B-A3B` 拥有 `E=256` 个路由专家（每 token 激活 `top-8`）。解码阶段算术强度（即使 `B=48, K=3` 亦仅 `~16.9 FLOPs/Byte`）远低于 BW1100 的 `147.5 FLOPs/Byte` 拐点，**解码耗时完全由每步从 HBM 读取的唯一专家权重总量决定**（Coupon-Collector 效应 $E_{\text{unique}} = 256 \times [1 - (1 - 8/256)^{B \cdot (K+1)}]$）：

| 单实例活跃并发 `B` | 无投机 `K=0` 唯一专家数 | `K=1`（验证 2 tok）唯一专家数 | `K=3`（验证 4 tok）唯一专家数 | 带宽放大倍数 (`K=3 / K=0`) | 最优步长裁决规则 |
| ---: | ---: | ---: | ---: | ---: | :--- |
| `1` | `8.0` | `15.8` | `30.5` | `3.8×` | 代码/低温度单流 `K=3` 最快（海光实测单流 `105–126 tok/s`） |
| `4` | `30.5` | `57.4` | `102.0` | `3.3×` | **带宽敏感区**：若总接受长度 `< 2.6`，`K=3` 耗时增幅超产出增幅，`K=1` 更稳 |
| **`6`（现网日均 `23÷4`）** | **`44.4`** | **`81.1`** | **`136.5`** | **`3.1×`** | **初始上线锁定 `K=1`**；若实测总接受长度 **`≥ 2.8 tok/步`** 则切 `K=3` |
| `8` | `57.4` | `102.0` | `163.3` | `2.8×` | 同上，以实测接受长度 `2.8` 为切换阈值 |
| `16+` | `102.0+` | `163.3+` | `222.4 → 251.6` | `≤ 2.2× → 1.5×` | 基础批次已接近读满 256 专家，多验证草稿几乎零额外权重带宽，`K=3` 全面占优 |

### 3.3 明确架构翻转触发条件（Reversal Triggers）

在以下任一前提发生实质改变前，**严禁偏离 `4 × (TP2 + EP2)` 锁定方案**：
1. **何时才切换为 `8 × TP1`**：仅当业务平均输入长度长期低于 `16K`、冷启动 `TTFT` SLA 放宽至 `> 3s`，且单机持续活跃解码并发长期高于 `64` 路时。
2. **何时才评估单机/跨机 `HCU Mooncake` PD 分离**：必须**同时满足**① 宿主机已完成离峰维护开启 `iommu=pt` 且 49 桥关闭 `PCIe ACS`，**以及**② 前缀缓存命中率跌破 `50%` 或单机总生成吞吐需求突破 `1,000 tok/s`（在开启 `chunk=8192` 后仍观测到显著 Prefill↔Decode 尾延迟互扰）。
3. **何时才开启 PLE 主机共享内存卸载（`{"cpu_offload":true,"dp_shared_memory":true}`）**：仅当单实例必须同时驻留超过 `60` 条满 `256K`（或需要满并发开放 `1,048,576` 1M 上下文）且宿主机空闲物理内存保底 `≥ 128 GiB`、已验证镜像包含 `vllm-plugin-das #820` 同机共享补丁时。

---

## 四、 四级精确显存账本与标准化投产配置

### 4.1 单卡 → 单 `TP2+EP2` 实例 → 整机 `4×(TP2+EP2)` 显存账本（`util = 0.88`）

| 显存科目 | 单张 BW1100 (`144.0 GiB`) | 单 `TP2+EP2` 实例 (`288.0 GiB`) | 整机 `4×(TP2+EP2)` (`1,152.0 GiB`) | 备注与核验口径 |
| :--- | ---: | ---: | ---: | :--- |
| **vLLM 静态分配预算 (`0.88`)** | `126.72 GiB` | `253.44 GiB` | `1,013.76 GiB` | 预留 `12%`（`17.28 GiB/卡`）防采样峰值与驱动碎片 OOM |
| **非 PLE 主干 + ViT + 2B MTP (`SlimQuant W8A8`)** | `~19.00 GiB` | `~38.00 GiB` | `~152.00 GiB` | 128 路由专家/卡 (`AITER` INT8) + 保留精度层 (`BF16`) |
| **20.5B INT8 PLE 表 (`cpu_offload: false`)** | `9.55 ~ 19.10 GiB` | `19.10 ~ 38.20 GiB` | `76.40 ~ 152.80 GiB` | 分片 `9.55 GiB/卡`（未分片全驻亦仅 `19.10 GiB/卡`）；**Host PLE = `0 GiB`** |
| **30 层 GDN 状态池 (`max_num_seqs=32`, `ReplaySSM`)** | `0.96 GiB` | `1.92 GiB` | `7.68 GiB` | `32 × 61.41 MiB`；`ReplaySSM` 避免 MTP 步数倍增状态槽 |
| **DTK / RCCL / `chunk=8192` / Decode 图捕获** | `~5.80 GiB` | `~11.60 GiB` | `~46.40 GiB` | 覆盖 `[1,2,4,8,12,16,24,32]` 全解码图桶 |
| **净可用 QSA + Indexer KV 池 (`fp8_e4m3`)** | **`81.9 ~ 91.4 GiB`** | **`163.8 ~ 182.8 GiB`** | **`655.2 ~ 731.2 GiB`** | 单实例可驻留 **`1,660 万 ~ 1,860 万` tokens**（`63~71` 路满 `256K`） |

### 4.2 宿主机与 Kubernetes 部署前置红线

1. **NUMA 与卡对硬约束**：上机先跑 `/opt/hyhal/bin/hy-smi --showtopo` 与 `numactl --hardware`，确认卡 `0,1` 与 `2,3` 归属 `NUMA 0`，卡 `4,5` 与 `6,7` 归属 `NUMA 1`。**严禁跨 Socket 组 `TP2`（如禁止 `3,4`）**。
2. **K8s Pod 资源与发布策略**：
   - 单 `TP2+EP2` Pod：`resources.requests.memory: "64Gi"`、`limits.memory: "128Gi"`；挂载内存型 `/dev/shm` `sizeLimit: 32Gi`；权重目录通过只读宿主机 NVMe 路径挂载（**严禁把权重解压或缓存在内存型 `/tmp` tmpfs**）。
   - 独占整卡节点必须设置 `spec.strategy.type: Recreate`（严禁 `RollingUpdate` 导致新 Pod 无卡 `Pending` 死锁），`startupProbe` 容忍度设为 `≥ 900s`（首次 AITER/图编译约 8–15 分钟，挂载持久化编译缓存目录加速二次重启）。

### 4.3 标准化单机四实例 + 顶层亲和路由启动脚本

```bash
#!/usr/bin/env bash
# 文件名: start_qwen4_bw1100_4xtp2ep2.sh
# 适用环境: 单台 8×144GB 海光 BW1100 (DCU vLLM 0.33.0-dtk2610 / vllm-plugin-das 0.36.0)
set -euo pipefail

MODEL_DIR="${MODEL_DIR:-/models/Qwen4-35B-A3B-channel-w8a8-slimquant}"
SERVED_NAME="${SERVED_NAME:-Qwen4-35B-A3B}"
LOG_DIR="${LOG_DIR:-./logs_qwen4_tp2ep2}"
BASE_PORT="${BASE_PORT:-8100}"
ROUTER_PORT="${ROUTER_PORT:-8000}"
MTP_TOKENS="${MTP_TOKENS:-1}"          # Wave 2 实测接受长度 >= 2.8 tok/step 后可覆写为 3
TEXT_ONLY_FLAG="${TEXT_ONLY_FLAG:-}"   # 纯文本/代码专池可设 TEXT_ONLY_FLAG="--language-model-only"
mkdir -p "$LOG_DIR"

# 海光 HCU / AITER / BoltOPs 核心环境变量
export VLLM_USE_MODELSCOPE=true
export VLLM_ROCM_USE_AITER=1
export VLLM_HCU_QSA_BACKEND=boltops
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1

declare -a PAIRS=("0,1" "2,3" "4,5" "6,7")
declare -a NUMAS=("0"   "0"   "1"   "1")

for idx in 0 1 2 3; do
  PAIR="${PAIRS[$idx]}"
  NUMA="${NUMAS[$idx]}"
  PORT=$((BASE_PORT + idx))
  echo "[Qwen4-Inst-${idx}] Launching TP2+EP2 on GPUs=${PAIR} (NUMA=${NUMA}) -> :${PORT}"
  HIP_VISIBLE_DEVICES="$PAIR" numactl --cpunodebind="$NUMA" --membind="$NUMA" \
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
      --attention-config.indexer_kv_dtype fp8 \
      --engram-config '{"cpu_offload":false}' \
      --max-model-len 262144 \
      --max-num-seqs 32 \
      --enable-chunked-prefill \
      --max-num-batched-tokens 8192 \
      --gpu-memory-utilization 0.88 \
      --enable-prefix-caching \
      --prefix-match-unit 64 \
      --async-scheduling \
      --use-replayssm \
      --enable-auto-tool-choice \
      --tool-call-parser qwen4 \
      --reasoning-parser qwen4 \
      --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","decode_cudagraph_capture_request_sizes":[1,2,4,8,12,16,24,32]}' \
      --speculative-config "{\"method\":\"mtp\",\"num_speculative_tokens\":${MTP_TOKENS}}" \
      ${TEXT_ONLY_FLAG} \
      > "${LOG_DIR}/vllm_inst${idx}_${PORT}.log" 2>&1 &
done

for idx in 0 1 2 3; do
  PORT=$((BASE_PORT + idx))
  echo "[Qwen4-Inst-${idx}] Waiting for :${PORT}/health ..."
  for _ in $(seq 1 300); do
    if curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      break
    fi
    sleep 3
  done
  curl -fsS "http://127.0.0.1:${PORT}/health" >/dev/null
done

echo "[Router] Starting cache-aware sglang-router on :${ROUTER_PORT} (threshold=0.55)..."
python3 -m sglang_router.launch_router \
  --policy cache_aware \
  --cache-threshold 0.55 \
  --balance-abs-threshold 3 \
  --balance-rel-threshold 1.5 \
  --host 0.0.0.0 \
  --port "$ROUTER_PORT" \
  --worker-urls \
    "http://127.0.0.1:${BASE_PORT}" \
    "http://127.0.0.1:$((BASE_PORT + 1))" \
    "http://127.0.0.1:$((BASE_PORT + 2))" \
    "http://127.0.0.1:$((BASE_PORT + 3))" \
  > "${LOG_DIR}/router_${ROUTER_PORT}.log" 2>&1 &
```

> **旧版 `vllm:0.28.1-dtk2610` 现场兼容说明**：若目标节点尚未升级至 `0.33.0+` / `vllm-plugin-das 0.36.0` 镜像，仅需移除 `0.33/0.36` 新增的 `--use-replayssm` 与 `--attention-config.indexer_kv_dtype fp8` 两项标志，并用镜像内 `vllm serve --help` 确认投机 `method` 名为 `mtp` 或 `qwen4_exp_mtp`，即可先行跑通 `4 × (TP2+EP2)` 拓扑重构。

---

## 五、 客户端与网关契约、上线冒烟及 InferBench Study 验收门禁

### 5.1 网关与客户端调用四条硬契约

1. **思考开关与禁传冲突字段**：关闭思考统一传 `"chat_template_kwargs": {"enable_thinking": false}`（或顶层 `reasoning_effort: "none"`）；**严禁在同一请求中同时传 `enable_thinking: false` 与 `reasoning_effort: "high"`**（解析器会直接判定冲突返回 `HTTP 400`）。注意 `preserve_thinking: false` 仅用于多轮对话剥离历史思维链以缩减后续 Prefill，**不能关闭当前轮思考**。
2. **双模态官方采样切换（防非思考态复读）**：
   - **思考模式（默认 `high` / `xhigh`）**：`temperature=1.0, top_p=0.95, top_k=20, presence_penalty=0.0`，且确保 `max_tokens ≥ 2048–8192`。
   - **非思考模式（辅助短任务 / 高频抽取）**：切换为 **`temperature=0.7, top_p=0.80, top_k=20, presence_penalty=1.5`**。
3. **思维链字段兼容**：客户端与评测器同时兼容读取 `message.reasoning_content` 与 `message.reasoning`（部分 HCU vLLM 构建使用 `reasoning` 字段名），正文统一读 `message.content`。
4. **结构化工具调用优先开 `"strict": true`**：自动启用 `qwen4` 原生行级 XML（`<function=NAME>`）的 **XGrammar 结构化标签约束**，100% 保证必填参数与 Schema 合规，且避免全局自由文本强套 `response_format=json_schema` 带来的 `25%–40%` TPOT 损耗。

### 5.2 上线前两波次 InferBench Study 极简定参闭环

依托同机两块对称半机（Socket 0 `:30010` 挂 `Inst 0,1` vs Socket 1 `:30020` 挂 `Inst 2,3`），在正式切流前仅需跑 **2 个快速单变量确认波次（每波 `replicates: 3`）** 即可封板：

- **Wave 1（MTP 步长 `K=1` vs `K=3` 实测拐点确认）**：
  - Control（Socket 0）：`num_speculative_tokens: 1`；Challenger（Socket 1）：`num_speculative_tokens: 3`。
  - 评测原子：`tool_call_structured_gate`、`spec_decode_code_edit`、`goodput_concurrency_sweep`（`C_half = 2, 8, 16, 32`）、`prefill_decode_interference`。
  - 晋级判据：在 `C_half = 12..16`（对应整机 `C = 24..32`）下，若 `K=3` 的实测总接受长度 `≥ 2.8 tok/步` 且 `goodput_tok_s_per_gpu` 净增 `≥ +10%`、`s2b_tpot_p95_ms ≤ 35 ms`，则晋级 `K=3`；否则锁定 `K=1`。
- **Wave 2（终胜配置 `builtin-500-v1` 防降智与 30 分钟长稳浸泡）**：
  - 执行 `Q1` 统一 500 题评测（`temp=0.0, seed=42, thinking_budget=256, max_tokens=2048`，锚点基线 `456/500 = 91.2%`）与 `S4` 30 分钟混合并发浸泡。

### 5.3 P0 / P1 上线放行门禁与一键回滚

- **P0 一票否决红线**：`error_count == 0`、`retracted_delta == 0`（零请求抢占回退）、`/opt/hyhal/bin/hy-smi` 单卡 HBM 峰值 **`≤ 92.0%`**、宿主机 `dmesg` 新增 `cgroup OOM == 0`、`tag_leak_count == 0`（零 `</think>` 泄漏）、`empty_content_count == 0`、`tool_call_structured_gate` `100%` 通过、`builtin-500-v1` 准确率 `≥ 90.0%`（相对 `91.2%` 锚点回退不超过 `1.2 pp`）。
- **P1 性能验收目标（相对现网 `TP4` 基线）**：
  - 单卡有效输出效率：从 `11.55–12.10 tok/s/card` 提升至 **`≥ 25–50+ tok/s/card`**；
  - 生产滑窗 `TTFT P95`：从 `115.8–119.7 s` 压降至 **`< 15.0 s`**；
  - 热解码 `TPOT P95`：从 `390–483 ms`（均值 `2,213 ms`）压降至 **`≤ 35–45 ms`**（消除均值反超 P95 的长尾冻结）。
- **回滚预案**：先在单台半机（2 个 `TP2+EP2` 实例）灰度挂载至 `sglang-router` 观察 24 小时；若任一 P0 指标越线，直接从 `sglang-router` 摘除新端口并拉起保留的原启动清单，秒级无损回切。

---

## 六、 参考资料与证据索引

1. 上游官方配方与模型规格 — [vLLM Recipes: Qwen/Qwen4-35B-A3B (`#77136` BW1100 144GB)](https://recipes.vllm.ai/Qwen/Qwen4-35B-A3B) · [SGLang Cookbook: Qwen4-35B-A3B](https://lmsysorg.mintlify.app/cookbook/autoregressive/Qwen/Qwen4-35B-A3B) · [Hugging Face: Qwen/Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B)
2. 海光官方插件与量化权重 — [HYGON-AI/vllm-plugin-das (`0.36.0` & `#820` PLE 同机共享 + ReplaySSM)](https://github.com/HYGON-AI/vllm-plugin-das) · [ModelScope: hygon/Qwen4-35B-A3B-channel-w8a8-slimquant](https://www.modelscope.cn/models/hygon/Qwen4-35B-A3B-channel-w8a8-slimquant) · [ModelScope: hygon/Qwen4-35B-A3B-Channel-w8a8-fp8-compressed-tensors](https://www.modelscope.cn/models/hygon/Qwen4-35B-A3B-Channel-w8a8-fp8-compressed-tensors) · [ModelScope: hygon/Qwen4-35B-A3B-Channel-w4a8-compressed-tensors](https://www.modelscope.cn/models/hygon/Qwen4-35B-A3B-Channel-w4a8-compressed-tensors)
3. 独立实测横评基准 — [FlitAI GPUWorks: 海光 BW 部署 Qwen4-35B-A3B 多引擎与量化实测](https://flitai.io/blog/gpuworks-qwen4-35b-a3b-hygon-bw-benchmark) · [Runcrate: Qwen4-35B-A3B vLLM vs SGLang 96-Run Benchmark](https://www.runcrate.ai/blog/qwen4-35b-a3b-vllm-vs-sglang-benchmark)
4. 仓库内关联规范 — [内网模型统一 500 题智力测试基线 (`intel-baseline.md`)](./intel-baseline.md) · [海光 BW1100 (144GB) 2026 模型选型与实测调研台 (`bw1100-144gb-2026-model-selection.html`)](./bw1100-144gb-2026-model-selection.html) · [DeepSeek-V4.1-Flash BW1100 部署方案 (`1223`)](./1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md)
