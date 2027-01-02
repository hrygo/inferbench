# 海光 BW1100（8×144.0 GiB）部署 DeepSeek-V4.1-Flash (1214) 最佳投产方案与理论性能目标

> **版本**：`v2.0-standalone` ｜ **核验日期**：2027-01-02 ｜ **所属体系**：[0102 · DeepSeek-V4 与 V4.1-Flash 代际对比总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) ｜ **姊妹方案**：[0102a · DeepSeek-V4-Flash (0731) 独立方案](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md)
> **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ`，整机 `1,152.0 GiB` HBM3，单卡 `354 TFLOPS` BF16 / `~850 TOPS` FP8·INT8，带宽 `2.4 TB/s`，双 NUMA Socket × 4 卡，机内 `HSW` 8×8 1-hop 专用全互联 + 宿主机 `2 MiB THP`）
> **目标模型**：**`DeepSeek-V4.1-Flash (1214)`**（`762.75B` 总参 = `40` 层非对称 CED MoE `E=384 Top-6` + `2` 层 `196.61B` `Engram` + `3` 层 MTP `E_mtp=128 Top-3` + `32` 层 `0.41B` 原生视觉塔 `deepseek_v41_vision`；`8.0B` 预填充 / `16.0B` 解码非对称激活，原生图文多模态 + 并行 Tool Calling，AA 综合智能 **`40.0`**）
> **统一口径**：显存与主机内存严格遵守 `1024` 二进制口径（`KiB / MiB / GiB`）；性能目标区分 **实测锚点**、**第一性原理校准纯解码稳态（`Steady-State`）** 与 **纯 HBM3 带宽物理上界（`Roofline UB`）**。

---

## 执行摘要：`DeepSeek-V4.1-Flash (1214)` 三套分级架构总裁决

| 决策维度 | **方案 B1（唯一默认 8 卡生产主推）**：`1×(TP8·DP8·EP8) + W4A8 + THP` | **方案 B3（原生 FP8 精度天花板）**：`1×(TP8·DP8·EP8) + FP8 + THP` | **方案 B2-Fixed（4 卡坏卡隔离容灾）**：`TP4+DP4+EP4 + W4A8 + THP` |
| :--- | :--- | :--- | :--- |
| **定位与适用边界** | **生产默认首选**：容量、吞吐、显存安全裕度全局最优（海光实测 `HumanEval 99% / GSM8K 98%`） | **高保真事实问答 / 代码精审上限**（海光 Cookbook PR `#808/#834`）：零 `W4A8` 反量化损失 | **仅用于节点出现单卡故障或维护隔离时的 4 卡单 NUMA 降级容灾**（绝非 8 卡常规首选） |
| **锁定量化权重** | `hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram`（唯一 GPU 权重 **`284.99 GiB`**） | `hygon/DeepSeek-V4.1-Flash-1214-Channel-FP8`（唯一 GPU 权重 `534.05 GiB` + 卸载 `~189.0 GiB` Engram） | `hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram` |
| **锁定容器镜像栈** | **`sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4`**（反向锁定 `DTK 26.04.1` 定制 `LightOp + Engram` 栈） | 同左（关 `W4A8_MASKED/CONTIGUOUS_HIPC=0`） | 同左 |
| **单卡物理权重占用** | **`44.35 GiB/卡`**（`275.02/8 + 9.97` 非路由复制） | **`75.48 GiB/卡`**（`524.08/8 + 9.97`，仅占 `52.4%` HBM） | `78.72 GiB/卡`（`275.02/4 + 9.97`，较 B1 多 `+34.37 GiB/卡` 权重税） |
| **宿主机 `2 MiB THP` / RAM** | **`~95.3 GiB`**（`~11.9 GiB/Rank`，`RAM ≥ 512 GiB` 稳跑，推荐 `768 GiB`） | **`~189.0 GiB`**（`~23.6 GiB/Rank`，**硬性要求 `RAM ≥ 768 GiB`**） | 单 4 卡进程 `~95.3 GiB`；同机双进程翻倍至 **`~190.6 GiB`**（需 `RAM ≥ 768 GiB`） |
| **整机有效净 KV 池** | **`529.60 ~ 572.48 GiB`**（海光运行时保守 `154M ~ 266M tokens`） | **`~298.56 GiB`**（`mem=0.85`，运行时保守 `86.9M ~ 139.1M tokens`） | 单 4 卡 `~126.0 GiB`（双实例合计较 B1 腰斩 `>55%`） |
| **核心调度与硬约束** | `ctx=262144, chunk=8192 (1024/rank), DISPATCH=2048, mem=0.89(或0.85), mrr=64, bs_decode=64, b=3(高并发2), AITER=0` | `ctx=262144, chunk=8192, DISPATCH=2048, mem=0.85, mrr=64, bs_decode=64, b=2, AITER=0` | **必锁 `chunk=8192 (2048/rank), DISPATCH=2048, mem=0.85, mrr=16/inst, b=2, AITER=0`** |
| **关键性能目标** | `C=1`: **`46.6 tok/s (21.5 ms)`**；`C=32`: **`938.5 tok/s`**；`C=64`: **`1,631.8 tok/s (39.2 ms)`** | `C=1`: `45.2 tok/s (22.1 ms)`；`C=64`: **`~1,495 tok/s (42.8 ms)`**（HBM `≤ 89%`） | 保障半机可用性且 `chunk/dp <= DISPATCH` 零崩溃 |

> **历史错误路线证伪**：原 `2 × (TP4+DP4+EP4) + chunk=32768 + mem=0.80` 存在三项致命硬伤：① `78.72 GiB/卡` 令 KV 腰斩 `>55%`；② 双进程 `per_rank` 令宿主机 `mlock` THP 翻倍至 `~190.6 GiB` 诱发 `512 GiB` 节点 OOMKill；③ `32768 / 4 = 8,192 > DISPATCH_TOKENS (2048)` **必触发 DeepEP 断言崩溃**。生产一律采用 **B1（或 B3）**，仅坏卡降级时启用修正后的 **B2-Fixed**。

---

## 一、 `762.75B` 分片级张量解剖与 `P0-04 (v1)` 法医级四根因还原

### 1.1 `var/20261223.zip` 原始分片（`96,087` 张量 / `48` 分片 / `718.41 GiB`）精确解剖

| 子模块 | 精确配置几何（源自 `config.json` 与 `model.safetensors.index.json`） | 参数量 | FP8 体积（`GiB`） | W4A8 体积（`GiB`） |
| :--- | :--- | ---: | ---: | ---: |
| **40 层非对称 CED 路由专家** | `H=5120, I_moe=2304`, **`E=384 Top-6`** ($p=1/64=1.5625\%$, `sqrtsoftplus + noaux_tc`), `compress_ratios` 43 项 = `2×[0]+18×[2]+20×[1]`（第 `2..19` 层 Prefill `2×` 压缩） | `543.58B` | `506.25`（含标度 `~511.2`） | `253.12`（含标度 `~268.20`） |
| **3 层非对称 `MTP / DSpark`** | `dspark_target_layer_ids=[37,38,39]`, **`E_mtp=128 Top-3`**, `config.json` 默认 `dspark_block_size=5` | `13.59B` | `12.66`（含标度 `~12.88`） | `6.33`（含标度 `~6.82`） |
| **43 层共享专家 + 非路由骨架** | `1` 共享专家（`1.52B = 1.42 GiB`）+ `CSA2` 投影 + 8 层 `Indexer` + `mHC`（`hc_mult=4`, 20 步 Sinkhorn）+ 词嵌入 + `LM Head` | `8.56B` | `~9.20` | `~9.20` |
| **32 层原生视觉编码塔** | `deepseek_v41_vision`: `H=1024, I=2816, 16 heads, patch=14, downsample=3, max_image_tokens=1024`（BF16） | `0.41B` | `0.77` | `0.77` |
| **GPU 唯一权重合计（不含 Engram）** | **路由专家（`EP` 切分）+ 非路由骨架/ViT（`attn_tp=1` 每卡复制 `9.97 GiB`）** | **`566.14B`** | **`~534.05`**（`524.08 + 9.97`） | **`~284.99`**（`275.02 + 9.97`） |
| **2 层静态 `Engram` 记忆表** | `layers.1`（`384,006,168 × 256`）+ `layers.14`（`384,016,682 × 256`），`per_rank` 驻留宿主机 `2 MiB THP` 匿名内存 | `196.61B` | `183.11`（含标度 `~189.0`） | `91.56`（含标度 **`~95.3`**） |
| **全模型总计** | 预填充 **`8.0B`** / 解码 **`16.0B`** 非对称激活 | **`762.75B`** | **`718.41`**（实测分片总字节） | `284.99` GPU + `~95.3` THP |

- **`CSA2` KV 双口径透明核算**：仅 `4` 层 `kv_source_layer_ids=[2,8,14,20]`（`512+64=576` 维，`2,8,14` 三层经 `2×` 压缩，等效 `2.5×576 = 1,440 elem/tok`）+ `8` 层 `index_source_layer_ids=[2,8,14,20,24,28,32,36]`（`128` 维，等效 `6.5×128 = 832 elem/tok`，`sliding_window=128`）：
  1. **上游原生 FP4 KV + FP4 Indexer 口径**：**`~890 B/tok`**（`0.869 KiB/tok`）；
  2. **海光 `sglang-das` 生产运行时口径**（FP8 K-Cache + Indexer + 3 层 MTP 草稿状态）：**`2.25 ~ 3.60 KiB/tok/Rank`**，外加固定 `5%` `PAGED_MQA_LOGITS` 预留（`7.20 GiB/卡`）。

### 1.2 `P0-04`（`1017-FP8 v1` 实机拦截）四项真实配置根因还原

审计 `var/20261223.zip/README.md` 原始启动命令证实，首版 `v1` 出现单卡 HBM 冲至 **`97.15%`**（击穿 `92.0%` 红线）、`07_prefix_r90` 混批 `TPOT P95` 从 `68.2 ms` 劣化至 **`280.0 ms`（`+310.8%`）**、`C=32` 仅 `155.9 tok/s` 的真实根因是四项叠加配置错误，**并非海光机内 `HSW 8×8 1-hop` 全互联矩阵缺陷**：
1. **未卸载 `~189.0 GiB` FP8 Engram**：单卡 GPU 权重高达 `98.60 GiB/卡`（占 `68.5%` HBM），叠加静态缓冲区直接顶爆显存；
2. **传入了 `--disable-radix-cache`**：令 `r90`（`90%` 共享前缀）压测命中率归零，每条请求重复冷算 `90%` Prefill 阻塞解码；
3. **`b=5` 撞上 `cuda_graph_max_bs_decode=32`**：只要任一 DP Rank 微偏至 `C_rank ≥ 6`（`6 × 6 = 36 > 32`）即全量退出静态图回退慢速 Eager；
4. **`chunk=32768`（`4096/rank`）与 `DISPATCH_TOKENS=256` 严重失配**：引发 DeepEP 分块抖动与极端长尾。

---

## 二、 整机拓扑架构与宿主机 `2 MiB THP` / `iommu=pt` 底座契约

```mermaid
flowchart TB
    RTR["离线加固 sglang-router (:8000)<br/>--policy cache_aware --dp-aware --cache-threshold 0.5<br/>--model-path LOCAL + HF_HUB_OFFLINE=1"]

    subgraph HOST_RAM["宿主机匿名 2 MiB THP 内存（0 GiB /dev/shm · ulimit memlock=-1）"]
      ENG["Engram Host Table (layers.1 / 14 · per_rank 分片)<br/>B1 W4A8: ~95.3 GiB (~11.9 GiB/Rank) ｜ B3 FP8: ~189.0 GiB (~23.6 GiB/Rank)"]
    end

    subgraph PCIE_SW["PCIe 5.0 Switch (离峰配置 iommu=pt + 关闭 49 桥 ACS 消除页表锁)"]
      UVA["HIP 独立侧流 PCIe 5.0 UVA 异步预取<br/>Layer 1 与 Layer 0 重叠 · Layer 14 与 Layers 2..13 重叠 (< 2 ms 残余)"]
    end

    subgraph HSW_MESH["8 × BW1100 (1,152.0 GiB HBM3) · HSW 8×8 1-hop 全互联矩阵"]
      EP8["TP8 · DP8 · EP8 (attn_tp=1, DeepEP + DeepGEMM + LightOp, AITER=0)<br/>B1: 44.35 GiB/卡 · 530–573 GiB 净 KV ｜ B3: 75.48 GiB/卡 · ~299 GiB 净 KV"]
    end

    RTR --> EP8
    ENG <--> UVA <--> EP8
```

**宿主机底座三项硬性契约**：
1. **必开 `2 MiB` 透明大页（THP）与无限锁定内存**：`cat /sys/kernel/mm/transparent_hugepage/enabled` 必须为 `[always]` 或 `[madvise]`；容器必传 `--ulimit memlock=-1:-1` 且 `HSA_USERPTR_FOR_PAGED_MEM=0`；将 `~95.3 GiB` 表页表项缩减 `512×`，根除 `4 KiB` 页导致的 `10×` TLB Miss。
2. **物理 RAM 选型红线**：`B1` 单实例最低 `512 GiB RAM`（生产推荐 `768 GiB` 以留足加载期 Page Cache 裕度）；**`B3 (1214-FP8+THP)` 或 `B2-Fixed` 双进程并跑必须配 `≥ 768 GiB RAM`**。
3. **离峰打通 `iommu=pt` + 关闭 49 桥 PCIe `ACS`**：消除 IOMMU Device `1481` 全页表翻译锁竞争与 Switch 上行绕回 CPU，加速 `Engram` 侧流 UVA DMA 与多模态高分图传输：
   ```bash
   sudo cp /etc/default/grub /etc/default/grub.bak
   sudo sed -i 's/GRUB_CMDLINE_LINUX="/GRUB_CMDLINE_LINUX="iommu=pt /' /etc/default/grub
   sudo grub2-mkconfig -o /boot/efi/EFI/kylin/grub.cfg
   for bdf in $(lspci -d "*:*:0604" | awk '{print $1}'); do
     sudo setpci -v -s "$bdf" ECAP_ACS+0x6.w=0000 || true
   done
   ```

---

## 三、 `1024` 二进制 HBM3 + 宿主机 THP 联合精确账本

### 3.1 单卡 `144.0 GiB` 与整机 `1,152.0 GiB` 显存/内存全科目账本

| 资源科目（二进制 `1 GiB = 1024^3 B`） | 方案 **B1** (`W4A8+THP`, `mem=0.85..0.89`) | 方案 **B3** (`FP8+THP`, `mem=0.85`) | 方案 **B2-Fixed** (`4卡容灾`, `mem=0.85`) |
| :--- | ---: | ---: | ---: |
| **单卡物理 HBM3 总量** | `144.00 GiB` | `144.00 GiB` | `144.00 GiB` |
| **静态分配预算 (`mem_fraction_static`)** | `122.40 ~ 128.16 GiB` | `122.40 GiB` | `122.40 GiB` |
| **其中：单卡物理权重（含 `9.97 GiB` 非路由复制）** | **`44.35 GiB`**（`34.38 + 9.97`） | **`75.48 GiB`**（`65.51 + 9.97`） | `78.72 GiB`（`68.75 + 9.97`） |
| **其中：`5% Paged MQA (7.20 GiB)` + 图 + 工作区** | `11.85 ~ 12.25 GiB` | `9.60 GiB` | `12.18 GiB` |
| **其中：单卡净可用 KV Cache 池** | **`66.20 ~ 71.56 GiB`** | **`~37.32 GiB`** | `~31.50 GiB` |
| **整机有效独立 KV 显存** | **`529.60 ~ 572.48 GiB`**（8 独立 Rank） | **`~298.56 GiB`**（8 独立 Rank） | `~126.0 GiB`/4卡 |
| **非静态余量（含 `ROCSHMEM 2.96 GiB/Rank`）** | `15.84 ~ 21.60 GiB` | `21.60 GiB` | `21.60 GiB` |
| **宿主机 `2 MiB THP` 匿名内存 / `/dev/shm`** | **`~95.3 GiB`** / `≤ 64 GiB` | **`~189.0 GiB`** / `≤ 64 GiB` | `~95.3 GiB`/进程 / `≤ 32 GiB` |

### 3.2 双口径有效 KV 总 Token 池与 `32K–256K` 安全驻留并发路数

- **B1 整机有效池**：上游 FP4 极限口径（`~890 B/tok`）达 `> 620M tokens`；按海光 `sglang-das` 运行时（**`2.25 ~ 3.60 KiB/tok/Rank`**）保守核算为 **`154.0M ~ 266.0M tokens`**。
- **B3 整机有效池**：海光运行时保守核算为 **`86.9M ~ 139.1M tokens`**（单张 `1080p` 截图最多仅占 `1,024` 视觉 tokens，对长窗并发影响 `< 1.6%`）。

| 等效会话上下文（含多模态图像 tokens） | **B1**（按最保守 `3.60 KiB/tok` `85%` 驻留） | **B1**（按中位 `2.25 KiB/tok` `85%` 驻留） | **B3 (`FP8+THP`)**（最保守 `3.60 KiB/tok`） |
| :--- | ---: | ---: | ---: |
| **`32K`（常规 Agent / 工具路由 + 4 图）** | **`≥ 3,995 路`** | `≥ 6,900 路` | **`≥ 2,250 路`** |
| **`64K`（多文件重构 + 多轮 UI 走查）** | **`≥ 1,997 路`** | `≥ 3,450 路` | **`≥ 1,125 路`** |
| **`128K`（长程自主终端 Agent）** | **`≥ 998 路`** | `≥ 1,725 路` | **`≥ 562 路`** |
| **`256K`（`262,144` 满窗全仓走查）** | **`≥ 499 路`**（仅受算力并发槽 `mrr=64~96` 约束） | `≥ 862 路` | **`≥ 281 路`** |

---

## 四、 第一性原理三层 Roofline 方程、`Engram` 预取机理与性能目标

### 4.1 `E=384, Top-6` 访存方程与 `Engram` 侧流异步预取重叠分析

1. **精确去重专家访存**：主干 `40` 层（$K/E = 6/384 = 1/64 = 1.5625\%$）与 `3` 层 MTP（$3/128 = 2.34375\%$）在整机验证批 $M = C \cdot (b + 1)$ 下的单卡去重路由权重访存为：
   $$W_{\text{routed,card}}(M) = \frac{W_{\text{main}}}{8}\left[1 - \left(1 - \frac{6}{384}\right)^{M}\right] + \frac{W_{\text{mtp}}}{8}\left[1 - \left(1 - \frac{3}{128}\right)^{M}\right]$$
   其中 `B1 (W4A8)` 单卡主干+MTP 路由上限仅 **`34.38 GiB/卡`**，`B3 (FP8)` 为 **`65.51 GiB/卡`**。
2. **`Engram` 侧流异步 PCIe 5.0 UVA 预取物理方程**：`Engram` 查表索引由输入 Token ID 的 `2/3/4-gram` 哈希在 Layer 0 执行前即可确定，运行时经独立 HIP 侧流异步拉取：`layers.1.engram` 与 `Embed + Layer 0` 重叠，`layers.14.engram` 与 `Layers 2..13` 完整重叠；在开启 `2 MiB THP` + `iommu=pt` 下，单步 `64` 路验证查表总 PCIe 净荷仅数 MiB，相对 `12` 层隐藏计算窗的残余暴露延迟满足 $T_{\text{engram,res}} < 2.0\text{ ms}$。
3. **完整解码周期**：
   $$T_{\text{cycle}}(M) = \frac{9.97\text{ GiB} + W_{\text{routed,card}}(M) + B_{\text{KV,card}}(C, L)}{0.72 \times 2.4\text{ TB/s}} + T_{\text{tile}}(M) + T_{\text{draft}}(b) + T_{\text{sync}} + T_{\text{engram,res}}$$
   除以平均接受长度 $\alpha \in [2.75, 3.05]$ 得到稳态 $\text{TPOT} = T_{\text{cycle}}(M)/\alpha$ 与 $\text{TPS} = 1000 \cdot C / \text{TPOT}$。

### 4.2 Prefill（含多模态视觉缓存）与 Decode（`C=1..64`）三层性能目标全表

| 工况与并发（`8 × 144.0 GiB` 整机） | **方案 B1 (`1×TP8·DP8·EP8 W4A8+THP`)** | **方案 B3 (`1×TP8·DP8·EP8 FP8+THP`)** | 物理瓶颈与收益锚点 |
| :--- | :--- | :--- | :--- |
| **Prefill `4K C=1` 冷 / `85%` 热** | **`0.04 ~ 0.06 s`** / **`0.04 s`** | `0.05 ~ 0.07 s` / `0.04 s` | 亚百毫秒响应 |
| **Prefill `64K C=1` 冷 / `85%` 热** | **`1.65 s`（`1.50~2.20 s`）** / **`0.28 s`** | `1.70 ~ 2.30 s` / `0.30 s` | `8.0B` 非对称预填充 + 稀疏 FlashMLA |
| **Prefill `105K C=16` 冷 / `85%` 热** | **`14.5 ~ 18.5 s`** / **`0.25 ~ 0.60 s`** | `15.0 ~ 19.5 s` / `0.28 ~ 0.65 s` | 8 路并行注意力彻底消除串行排队 |
| **Prefill `256K C=1` 冷 / `85%` 热** | **`8.20 s`（`7.50~10.8 s`）** / **`1.30 s`** | `8.50 ~ 11.2 s` / `1.35 s` | `CSA2` 压缩有效抑制超长窗平方膨胀 |
| **多模态 `1080p` UI 图 + `16K` (`C=1`)** | 首轮 **`0.38 ~ 0.55 s`** / 第 2 轮 **`0.09 ~ 0.14 s`（快 `3.8×`）** | 同左 | 32 层 ViT 仅 `~120 ms`，次轮视觉 RadixCache 跳过 |
| **Decode `4K C=1`** (`b=3`) | `UB 393` ｜ **稳态 `46.6 / 21.5 ms`**（E2E `~42–45`） | `UB 370` ｜ 稳态 `45.2 / 22.1 ms` | 低并发单步仅激活极少量专家，B1/B3 延迟接近 |
| **Decode `4K C=2`** (`b=3`) | `UB 758` ｜ **稳态 `91.3 / 21.9 ms`** | `UB 710` ｜ 稳态 `88.4 / 22.6 ms` | 单步延迟几乎不随低并发增长 |
| **Decode `4K C=16`** (`b=3`) | `UB 2,364` ｜ **稳态 `585.9 / 27.3 ms`**（`73.2 tok/s/卡`，E2E `~450–495`） | `UB 2,050` ｜ 稳态 `548.0 / 29.2 ms` | `384E Top-6` 极低重叠率释放高效率区 |
| **Decode `4K C=32`** (`b=2`) | `UB 3,400` ｜ **稳态 `938.5 / 34.1 ms`**（E2E `~760–830`，**较 `v1` `155.9` 提速 `5.1×–6.0×`**） | `UB 2,860` ｜ 稳态 `868.0 / 36.9 ms` | 根除 `v1` 四缺陷后吞吐实现数量级跃升 |
| **Decode `4K C=64`** (`b=2`) | `UB 5,824` ｜ **稳态 `1,631.8 / 39.2 ms`**（`204.0 tok/s/卡`，E2E `~1,280–1,410`） | `UB 4,480` ｜ 稳态 **`~1,495 / 42.8 ms`**（`186.9 tok/s/卡`） | B1 凭 `34.38 GiB/卡` 薄路由专家达成高并发带宽优势 |
| **Decode `105K` 热解码 `C=16`** (`b=3`) | **稳态 `583.4 / 27.4 ms`**（较 `4K` 退化 **`< 0.5%`**） | 稳态 `545.5 / 29.3 ms` | `CSA2` 4 层 KV 令超长程解码带宽税趋近于零 |

---

## 五、 `sf_b075-dpskv4` 加固容器、参数化 Worker、离线 Router 与 8 卡 K8s 清单

### 5.1 宿主机非特权容器拉起脚本（`/dev/mkfd` + `2 MiB THP` 核验 + NVMe JIT 缓存）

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

grep -E '\[always\]|\[madvise\]' /sys/kernel/mm/transparent_hugepage/enabled >/dev/null || {
  echo "[WARN] 宿主机未启用 2 MiB THP，请执行: echo always | sudo tee /sys/kernel/mm/transparent_hugepage/enabled" >&2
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
  --cap-add=SYS_PTRACE --cap-add=SYS_NICE \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1:-1 \
  --ipc=host --network=host \
  "${EXTRA_MOUNTS[@]}" \
  -v "${JIT_CACHE_DIR}/deepgemm:/root/.cache/deep_gemm" \
  -v "${JIT_CACHE_DIR}/triton:/root/.triton/cache" \
  -v "${MODEL_DIR}:/models/dsv41:ro" \
  "$WORKER_IMAGE" sleep infinity
```

### 5.2 容器内 Worker 一键参数化启动脚本（兼容 `B1 / B3 / B2_FIXED` + 解析器自动探测）

```bash
#!/usr/bin/env bash
# 文件名: start_dsv41_1214_worker.sh
# DEPLOY_PROFILE=B1       (默认主力: 8卡 W4A8 + THP, mem=0.89/0.85, chunk=8192, mrr=64, b=3)
# DEPLOY_PROFILE=B3       (精度上限: 8卡 FP8 + THP, 需 RAM>=768GiB, mem=0.85, chunk=8192, b=2)
# DEPLOY_PROFILE=B2_FIXED (4卡坏卡容灾: 4卡 W4A8 + THP, mem=0.85, chunk=8192, DISPATCH=2048, mrr=16, b=2)
set -euo pipefail

[[ -f /etc/profile.d/vendor.sh ]] && source /etc/profile.d/vendor.sh
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY DCU_VISIBLE_DEVICES

DEPLOY_PROFILE="${DEPLOY_PROFILE:-B1}"
export PYTHONPATH="/home/sglang/sglang-das/python${PYTHONPATH:+:$PYTHONPATH}"
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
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
export SGLANG_USE_AITER=0 SGLANG_USE_AITER_AG=0 SGLANG_ROCM_USE_AITER_MOE=0
export SGLANG_KVALLOC_KERNEL=0 HSA_USERPTR_FOR_PAGED_MEM=0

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
    export SGLANG_USE_W4A8_MASKED_HIPC=1 SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1
    TP_SIZE="${TP_SIZE:-8}"; DP_SIZE="${DP_SIZE:-8}"; EP_SIZE="${EP_SIZE:-8}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.89}"
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-64}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-3}"
    ;;
  B3)
    export SGLANG_USE_W4A8_MASKED_HIPC=0 SGLANG_USE_W4A8_CONTIGUOUS_HIPC=0
    TP_SIZE="${TP_SIZE:-8}"; DP_SIZE="${DP_SIZE:-8}"; EP_SIZE="${EP_SIZE:-8}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.85}"
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-64}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"
    ;;
  B2_FIXED)
    export SGLANG_HCU_ENABLE_DSV41_W4A8_ENGRAM_LOAD_OPTIMIZATION=1
    export SGLANG_USE_W4A8_MASKED_HIPC=1 SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1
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
  --model-path "$MODEL_PATH" --served-model-name "$SERVED_NAME" \
  --model-loader-extra-config '{"enable_multithread_load": true,"num_threads": 64}' \
  --tp-size "$TP_SIZE" --dp-size "$DP_SIZE" --ep-size "$EP_SIZE" \
  --enable-dp-attention --enable-dp-lm-head \
  --host 0.0.0.0 --port "$PORT" --trust-remote-code \
  --context-length "$CONTEXT_LENGTH" --chunked-prefill-size "$CHUNKED_PREFILL_SIZE" \
  --mem-fraction-static "$MEM_FRACTION_STATIC" --cpu-offload-gb 0 \
  --dist-timeout 1800 --watchdog-timeout 600 \
  --max-running-requests "$MAX_RUNNING_REQUESTS" \
  --cuda-graph-backend-prefill disabled --cuda-graph-max-bs-decode "$CUDA_GRAPH_MAX_BS_DECODE" \
  --moe-runner-backend deep_gemm --moe-a2a-backend deepep --deepep-mode auto \
  --speculative-algorithm DSPARK --speculative-dspark-block-size "$DSPARK_BLOCK_SIZE" \
  --speculative-moe-a2a-backend deepep --speculative-moe-runner-backend deep_gemm \
  --reasoning-parser "$REASONING_PARSER" --tool-call-parser "$TOOL_CALL_PARSER" \
  --enable-metrics --enable-cache-report
```

### 5.3 离线加固 `sglang-router` 与 8 卡整机 K8s `Recreate` 编排

```bash
# 强制挂本地权重只读目录 + HF_HUB_OFFLINE=1 + --model-path / --tokenizer-path (根治离线 sglang#29764 120s 假死)
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
docker run -d --name dsv41-sgl-router \
  --restart unless-stopped --network host --cpus 4 --memory 8g \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e http_proxy="" -e https_proxy="" -e HTTP_PROXY="" -e HTTPS_PROXY="" \
  -v "${MODEL_DIR}:/models/dsv41:ro" \
  "${ROUTER_IMAGE:-<internal-registry>/hygon/sglang-router:v0.3.2}" \
  --host 0.0.0.0 --port 8000 \
  --model-path /models/dsv41 --tokenizer-path /models/dsv41 \
  --worker-urls "http://127.0.0.1:8001" \
  --policy cache_aware --dp-aware --cache-threshold 0.5 \
  --balance-abs-threshold 4 --balance-rel-threshold 1.5 \
  --eviction-interval 60 --max-tree-size 67108864 \
  --request-timeout-secs 3600 --prometheus-port 29000
```

```yaml
# k8s_dsv41_1214_fullnode.yaml (8 卡独占整机模板；强制 strategy.type: Recreate 与 64Gi dshm 上限)
apiVersion: apps/v1
kind: Deployment
metadata:
  name: dsv41-1214-tp8dp8ep8
spec:
  replicas: 1
  strategy:
    type: Recreate
  selector:
    matchLabels:
      app: dsv41-1214-tp8dp8ep8
  template:
    metadata:
      labels:
        app: dsv41-1214-tp8dp8ep8
    spec:
      containers:
        - name: sglang-worker
          image: <internal-registry>/hygon/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4
          command: ["bash", "-lc", "DEPLOY_PROFILE=B1 /workspace/start_dsv41_1214_worker.sh"]
          resources:
            requests: { cpu: "96", memory: "640Gi", dcu-bw1100: "8" }
            limits:   { cpu: "128", memory: "768Gi", dcu-bw1100: "8" }
          startupProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 10
            failureThreshold: 90
          readinessProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 10
            timeoutSeconds: 5
          volumeMounts:
            - { name: dshm, mountPath: /dev/shm }
            - { name: hyhal, mountPath: /opt/hyhal, readOnly: true }
            - { name: model, mountPath: /models/dsv41, readOnly: true }
            - { name: jit-cache, mountPath: /root/.cache/deep_gemm }
      volumes:
        - { name: dshm, emptyDir: { medium: Memory, sizeLimit: 64Gi } }
        - { name: hyhal, hostPath: { path: /opt/hyhal } }
        - { name: model, hostPath: { path: /models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram } }
        - { name: jit-cache, hostPath: { path: /data/cache/dsv41_jit_cache/deepgemm } }
```

---

## 六、 `V4.1-Flash` 6 合 1 多模态与并行工具 Gate-0 探针、P0 红线与秒级逃生表

### 6.1 纯 Python 标准库 6 合 1 零依赖 Gate-0 冒烟探针（含 `zlib/struct` `1080p` PNG）

```bash
python3 - << 'PY'
import base64, concurrent.futures, http.client, json, os, struct, time, zlib

HOST = os.environ.get("ROUTER_HOST", "127.0.0.1")
PORT = int(os.environ.get("ROUTER_PORT", "8000"))
WORKER_PORT = int(os.environ.get("WORKER_PORT", "8001"))
MODEL = os.environ.get("SERVED_MODEL", "deepseek-v4.1-flash-1214")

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
    row_top = b"\x00" + (b"\x1e\x40\xaf" * (w // 2)) + (b"\x05\x96\x69" * (w - w // 2))
    row_bot = b"\x00" + (b"\xf8\xfa\xfc" * (w // 2)) + (b"\xd9\x77\x06" * (w - w // 2))
    raw = row_top * (h // 2) + row_bot * (h - h // 2)
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, level=1)) + chunk(b"IEND", b"")
    return base64.b64encode(png).decode("ascii")

# [1/6] Worker 运行态元信息与 8-Rank 投机接受率极差检查
st_i, info, _ = req_json(WORKER_PORT, "GET", "/get_server_info")
assert st_i == 200 and isinstance(info, dict), f"/get_server_info 异常: {st_i}"
ranks = info.get("internal_states") or []
acc = [r.get("avg_spec_accept_length") for r in ranks if isinstance(r, dict) and r.get("avg_spec_accept_length")]
skew = (max(acc) - min(acc)) if len(acc) >= 2 else 0.0
assert skew <= 0.80, f"8-Rank 接受率极差超 P0 红线: {skew:.3f}"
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
tokens = [f"ID_bw1100_dsv41_r{i}_{'a1b2c3d4' * (i + 1)}" for i in range(4)]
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
o_fin, _ = chat({"model": MODEL, "temperature": 0, "max_tokens": 256, "tools": tools, "messages": [
    {"role": "user", "content": "请同时并行调用 check_hbm 和 check_thp 检查 <bw1100-node-id> 节点。"},
    o_par["choices"][0]["message"],
    {"role": "tool", "tool_call_id": tc_par[0]["id"], "content": '{"hbm_pct": 84.2}'},
    {"role": "tool", "tool_call_id": tc_par[1]["id"], "content": '{"thp": "always"}'},
]})
fin_ct = o_fin["choices"][0]["message"].get("content") or ""
assert fin_ct.strip() and "</think>" not in fin_ct and "<｜DSML｜" not in fin_ct, f"多轮续写异常或 DSML 泄漏: {fin_ct!r}"
print("[GATE0-6/6 PASS] Multi-Turn Reasoning Preservation & Clean Final Answer OK")
PY
```

### 6.2 `V4.1-Flash` 调用契约、六条 P0 红线与秒级逃生表

- **四条运行契约**：① 开启 `DSPARK` 严禁传 `"return_logprob": true`；② 多轮带 `tools` 会话必须在历史 `assistant` 消息中原样回传 `reasoning_content`；③ 网关按需管控 `reasoning_effort`，防超长思维链挤占并发；④ 面向企业事实知识问答须挂接 RAG 引用校验，补齐 `36.0%` 无幻觉短板。
- **六条 P0 红线**：单卡 HBM `≤ 92.0%` 且宿主机零新增 `cgroup OOM`、`S2b 105K TPOT P95 ≤ 50.0 ms`（混批 `r90 ≤ 70.0 ms`）、8-Rank 接受率极差 `≤ 0.80`、`num_retracted_reqs` 增量 `≤ 2`、热前缀命中率 `≥ 75.0%` 且 Router 延迟 `< 2.0 ms`、`</think>`/`<｜DSML｜`/`U+FFFD`/空正文/`#34189` 篡改 `== 0`。

| 现场观测异常现象 | 第一顺位单变量逃生动作（无需重编镜像） |
| :--- | :--- |
| 图捕获 OOM 或运行期单卡 HBM 越过 `92.0%` | 核验 `--context-length 262144`；将 `MEM_FRACTION_STATIC` 由 `0.89` 回调至 **`0.85`**（必要时 `CUDA_GRAPH_MAX_BS_DECODE=32`） |
| 触发 `dispatch_tokens_per_rank` DeepEP 断言崩溃 | 核对 `CHUNKED_PREFILL_SIZE / DP_SIZE <= DISPATCH_TOKENS`，将 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 升至 **`4096`** |
| 启动期报 `hipHostRegister` 失败或宿主机 OOMKill | 核验 `2 MiB THP` 已开、`--ulimit memlock=-1:-1`、`HSA_USERPTR_FOR_PAGED_MEM=0`，加载前 `sync && echo 3 > /proc/sys/vm/drop_caches`（B3 必配 `768 GiB RAM`） |
| 8-Rank 接受率极差 `> 0.8` 或 `r90` 混批 `TPOT P95 > 70 ms` | 将 `DSPARK_BLOCK_SIZE` 下调至 **`2`**；确认未传 `--disable-radix-cache` 且 Router 已带 `--dp-aware` |
| 离线 `sglang-router` `/health` 挂死 `120 s`（`sglang#29764`） | 补齐 `-e HF_HUB_OFFLINE=1`、`unset http_proxy https_proxy` 及本地 `--model-path` / `--tokenizer-path` |
| 输出乱码或 `#34189` 篡改 | 按序二分排查：① 关 `DSPARK` → ② `SGLANG_HCU_FUSED_MHC_BOUNDARY=0` → ③ `SGLANG_USE_LIGHTOP_GROUP_FP8_QUANT=0` |

---

## 七、 下一阶段离线工程包、Study 编排蓝图与证据索引

- **离线工程包与 `SGLangValidationRule` 适配**：下一阶段将在 `specs/0102b-deepseek-v4.1-flash-bw1100/` 交付完整离线套件与多波次 Study YAML：
  - 适配 `inferbench/adapters/engines/sglang_rules.py`：`DP_CHUNK_SCALE_MISMATCH` 识别 `effective_server_info.chunked_prefill_size == cli_chunk // dp_size`（`8192 // 8 == 1024`），并将 DeepEP 分发阈值参数化为按 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK`（`2048`/`4096`）校验；
  - 建议验收波次：`Wave 1`（`B1`: `DSPARK b=3` vs `b=2`）、`Wave 2`（`B1`: `chunk=8192` vs `16384 + DISPATCH=4096`）、`Wave 3`（`B1 W4A8+THP` vs **`B3 1214-FP8+THP`** `768 GiB` 精度与吞吐终极对决）。
- **关联资产与证据**：[0102 · 双模型对比总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) · [1223 V4.1 历史部署清单](./1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md) · [DTK 26.10 升级方案 (`0101`)](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) · `var/20261223.zip`（`config.json` / `model.safetensors.index.json` / `README.md`）· [Artificial Analysis: DeepSeek-V4.1-Flash (`40.0`)](https://artificialanalysis.ai/models/deepseek-v4-1-flash) · [HYGON-AI/inference-cookbook-das (PR `#808/#834`)](https://github.com/HYGON-AI/inference-cookbook-das)。
