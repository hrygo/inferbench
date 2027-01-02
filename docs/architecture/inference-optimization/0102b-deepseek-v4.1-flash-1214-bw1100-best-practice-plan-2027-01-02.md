# 海光 BW1100（8×144.0 GiB）部署 DeepSeek-V4.1-Flash (1214) 最佳投产方案与理论性能目标

> **版本**：`v2.1-standalone` ｜ **核验日期**：2027-01-02 ｜ **所属体系**：[0102 · DeepSeek-V4 与 V4.1-Flash 代际对比总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) ｜ **姊妹方案**：[0102a · DeepSeek-V4-Flash (0731) 独立方案](./0102a-deepseek-v4-flash-0731-bw1100-best-practice-plan-2027-01-02.md)
> **硬件底座**：单机 `8 × 海光 BW1100 144.0 GiB HBM3`（`gfx938` / `NMZ` 芯片代号，整机 `1,152.0 GiB` HBM3，单卡 `354 TFLOPS` BF16 / `~850 TOPS` FP8·INT8，带宽 `2.4 TB/s`，双 NUMA Socket × 4 卡，机内 `HSW` 片间交换矩阵 `8×8 1-hop` 专用全互联 + 宿主机 `2 MiB THP`；现网物理机实测 `256C / 1,506.4 GiB ≈ 1.5 TiB RAM`）
> **目标模型**：**`DeepSeek-V4.1-Flash (1214)`**（`762.75B` 总参 = `40` 层非对称 CED MoE `E=384 Top-6` + `2` 层 `196.61B` `Engram` + `3` 层 MTP `E_mtp=128 Top-3` + `32` 层 `0.41B` 原生视觉塔 `deepseek_v41_vision`；`8.0B` 预填充 / `16.0B` 解码非对称激活，原生图文多模态 + 并行 Tool Calling，AA 综合智能 **`40.0`**）
> **统一口径**：显存与主机内存严格遵守 `1024` 二进制口径（`KiB / MiB / GiB`）；性能目标区分 **实测锚点**、**显式闭式纯解码稳态（`Steady-State`）** 与 **纯 HBM3 带宽物理上界（`Roofline UB`）**。术语与压测代号（`S2b`/`S2c`/`S2d`/`r90`）详见 [0102 §六](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md)。

---

## 执行摘要：`DeepSeek-V4.1-Flash (1214)` 三套分级架构总裁决

| 决策维度 | **方案 B1（唯一默认 8 卡生产主推）**：`1×(TP8·DP8·EP8) + W4A8 + THP` | **方案 B3（原生 FP8 精度天花板）**：`1×(TP8·DP8·EP8) + FP8 + THP` | **方案 B2-Fixed（4 卡坏卡隔离容灾）**：`TP4+DP4+EP4 + W4A8 + THP` |
| :--- | :--- | :--- | :--- |
| **定位与适用边界** | **生产默认首选**：容量、吞吐、显存安全裕度全局最优（海光实测 `HumanEval 99% / GSM8K 98%`） | **高保真事实问答 / 代码精审上限**（`HYGON-AI/inference-cookbook-das` PR `#808/#834`）：零 `W4A8` 反量化损失 | **仅用于节点出现单卡故障或维护隔离时的 4 卡单 NUMA 降级容灾**（绝非 8 卡常规首选） |
| **锁定量化权重** | **`hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram`**（**现网已在用生产权重**；按 `config.json` 几何推算 GPU **`~284.93 GiB`**） | `hygon/DeepSeek-V4.1-Flash-1214-Channel-FP8`（实测分片精确闭合 GPU **`529.41 GiB`** + 卸载 **`189.00 GiB`** Engram = `718.41 GiB`） | `hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram` |
| **锁定容器镜像栈** | **`sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4`**（反向锁定 `DTK 26.04.1` 定制 `LightOp + Engram` 栈；专属节点暂缓升级宿主机驱动） | 同左（关 `W4A8_*_HIPC=0` + `W4A8_ENGRAM_LOAD_OPTIMIZATION=0`，开 `FP8_W8A8_MOE=1` + `DEEPGEMM_MOE=1`） | 同左 |
| **单卡物理权重占用** | **`44.31 GiB/卡`**（`275.00/8 + 9.93` 非路由复制） | **`74.87 GiB/卡`**（`519.48/8 + 9.93`，占 `52.0%` HBM） | `78.68 GiB/卡`（`275.00/4 + 9.93`，较 B1 多 `+34.37 GiB/卡` 权重税） |
| **宿主机 THP / RAM / K8s Pod 配额** | **`~95.3 GiB`** THP（`~11.9 GiB/Rank`）；裸机 `RAM ≥ 512 GiB`（现网 `~1.5 TiB`）；K8s Pod 调至 **`640Gi Guaranteed`** | **`189.00 GiB`** THP（`~23.6 GiB/Rank`）；裸机 **`RAM ≥ 768 GiB`**（推荐 `≥ 1 TiB`）；K8s Pod **`896Gi–1024Gi Guaranteed`** | 单 4 卡进程 `~95.3 GiB`（Pod `384Gi`）；同机双进程翻倍至 **`~190.6 GiB`**（需 `RAM ≥ 768 GiB`） |
| **整机有效净 KV 池（`mem=0.85`）** | **`521.76 GiB`**（海光运行时 `152.0M ~ 243.2M tokens`；`0.89` 调优上限 `567.84 GiB / 264.6M`） | **`288.00 GiB`**（运行时 `83.9M ~ 134.2M tokens`） | 单 4 卡 `131.36 GiB`（`38.3M/4卡`；双实例合计较 B1 缩水 `~50%`） |
| **核心调度与硬约束** | `ctx=262144, chunk=8192 (1024/rank), DISPATCH=2048, mem=0.85 (纯文本上限 0.89), mrr=64, bs_decode=64, b=3 (C≥32 重启切 2), AITER=0` | `ctx=262144, chunk=8192, DISPATCH=2048, mem=0.85, mrr=64, bs_decode=64, b=2, AITER=0` | **必锁 `chunk=8192 (2048/rank), DISPATCH=2048, mem=0.85, mrr=16/inst, b=2, AITER=0` + `GPU_IDS`/`NUMA_NODE` 隔离** |
| **关键性能目标** | `C=1`: **`50.3 tok/s (19.9 ms)`**；`C=32`: **`1,012.7 tok/s`**；`C=64`: **`1,612.1 tok/s (39.7 ms)`** | `C=1`: `49.3 tok/s (20.3 ms)`；`C=64`: **`1,353.1 tok/s (47.3 ms)`**（HBM `≤ 89%`） | 保障半机可用性且 `chunk/dp <= DISPATCH` 零崩溃 |

> **历史错误路线证伪**：原 `2 × (TP4+DP4+EP4) + chunk=32768 + mem=0.80` 存在三项致命硬伤：① `78.68 GiB/卡` 令单卡 KV 缩水 `~50%`；② 双进程 `per_rank` 令宿主机 `mlock` THP 翻倍至 `~190.6 GiB`，在平台默认 `512Gi` 容器限额下极易触发 `cgroup OOM`；③ `32768 / 4 = 8,192 > DISPATCH_TOKENS (2048)` **必触发 DeepEP 断言崩溃**。生产一律采用 **B1（或 B3）**，仅坏卡降级时启用修正后的 **B2-Fixed**。

---

## 一、 `762.75B` 分片级张量解剖与历史拦截事件 `1017-FP8 v1` 四根因还原

### 1.1 `var/20261223.zip` 原始分片（`96,087` 张量 / `48` 分片 / `718.41 GiB`）精确解剖

| 子模块 | 精确配置几何（源自 `config.json` 与 `model.safetensors.index.json`） | 参数量 | FP8 实测闭合体积（`GiB`） | W4A8 几何推算体积（`GiB`）\* |
| :--- | :--- | ---: | ---: | ---: |
| **40 层非对称 CED 路由专家** | `H=5120, I_moe=2304`, **`E=384 Top-6`** ($p=1/64=1.5625\%$, `sqrtsoftplus + noaux_tc`), `compress_ratios` 43 项 = `2×[0]+18×[2]+20×[1]` 主干 `+ 3×[0]` MTP（第 `2..19` 层 Prefill `2×` 压缩） | `543.58B` | `506.25`（含 per-channel FP32 scale `0.56` = **`506.81`**） | `253.12`（含分组标度/余量 `~268.18`） |
| **3 层非对称 `MTP / DSpark`** | `dspark_target_layer_ids=[37,38,39]`, **`E_mtp=128 Top-3`**, `config.json` 默认 `dspark_block_size=5` | `13.59B` | `12.66`（含 scale `0.014` = **`12.67`**） | `6.33`（含标度 `~6.82`） |
| **43 层共享专家 + 非路由骨架** | `1` 共享专家（`1.52B = 1.42 GiB`）+ `CSA2` 投影 + 8 层 `Indexer` + `mHC`（`hc_mult=4`, 20 步 Sinkhorn）+ 词嵌入 + `LM Head` | `8.56B` | **`9.16`** | `~9.16` |
| **32 层原生视觉编码塔** | `deepseek_v41_vision`: `H=1024, I=2816, 16 heads, patch=14, downsample=3, max_image_tokens=1024`（BF16） | `0.41B` | **`0.77`** | `0.77` |
| **GPU 唯一权重合计（不含 Engram）** | **路由专家（`EP` 切分）+ 非路由骨架/ViT（`attn_tp=1` 每卡复制 `9.93 GiB`）** | **`566.14B`** | **`529.41`**（`519.48 + 9.93`） | **`~284.93`**（`275.00 + 9.93`） |
| **2 层静态 `Engram` 记忆表** | `layers.1`（`384,006,168 × 256`）+ `layers.14`（`384,016,682 × 256`），`per_rank` 驻留宿主机 `2 MiB THP` 匿名内存 | `196.61B` | `183.11`（shards `47/48` 含标度 **`189.00`**） | `91.56`（含标度 **`~95.3`**） |
| **全模型总计** | 预填充 **`8.0B`** / 解码 **`16.0B`** 非对称激活 | **`762.75B`** | **`718.41`**（`771,381,781,336 B` 精确闭合） | `~284.93` GPU + `~95.3` THP |

> \* **口径说明**：FP8 列由 `var/20261223.zip/model.safetensors.index.json`（`is_per_channel: True`）逐张量精确闭合（`529.41 + 189.00 = 718.41 GiB`）；W4A8 列对应**现网已在用生产权重 `hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram`**，因本仓库仅存档 `1017-FP8` 分片索引，W4A8 分项体积按 `config.json` 张量几何叠加保守 `~+6%` 分组量化标度与非量化层余量推算，精确字节以现网模型盘 `model.safetensors.index.json` 与 `du -sh` 为准。

- **`CSA2` KV 双口径透明核算**：仅 `4` 层 `kv_source_layer_ids=[2,8,14,20]`（`512+64=576` 维，`2,8,14` 三层经 `2×` 压缩，等效 `2.5×576 = 1,440 elem/tok`）+ `8` 层 `index_source_layer_ids=[2,8,14,20,24,28,32,36]`（`128` 维，等效 `6.5×128 = 832 elem/tok`，`sliding_window=128`）：
  1. **上游原生 FP4 KV + FP4 Indexer 口径**：**`~890 B/tok`**（`0.869 KiB/tok`）；
  2. **海光 `sglang-das` 生产运行时口径**（FP8 K-Cache + Indexer + 3 层 MTP 草稿状态）：**`2.25 ~ 3.60 KiB/tok/Rank`**；外加 `SGLANG_DSV41_PAGED_MQA_LOGITS_FREE_MEM_FRACTION=0.05`（**语义为加载权重与捕获图后剩余可用显存 Free Mem 的 `5%`**，而非整卡 `144 GiB` 的 `5%`）。

### 1.2 历史拦截事件 `1017-FP8 v1`（原内部编号 `P0-04`）四项真实配置根因还原

审计 `var/20261223.zip/README.md` 原始启动命令证实，首版 `1017-FP8 v1` 出现单卡 HBM 冲至 **`97.15%`**（击穿 `92.0%` 红线）、`07_prefix_r90` 混批 `TPOT P95` 从 `68.2 ms` 劣化至 **`280.0 ms`（`+310.8%`）**、`C=32` 仅 `155.9 tok/s` 的真实根因是四项叠加配置错误，**并非海光机内 `HSW 8×8 1-hop` 全互联矩阵缺陷**：
1. **未卸载 `189.00 GiB` FP8 Engram**：单卡 GPU 权重高达 `98.60 GiB/卡`（占 `68.5%` HBM），叠加静态缓冲区直接顶爆显存；
2. **传入了 `--disable-radix-cache`**：令 `r90`（`90%` 共享前缀）压测命中率归零，每条请求重复冷算 `90%` Prefill 阻塞解码；
3. **`b=5` 撞上 `cuda_graph_max_bs_decode=32`**：只要任一 DP Rank 微偏至 `C_rank ≥ 6`（`6 × 6 = 36 > 32`）即全量退出静态图回退慢速 Eager；
4. **`chunk=32768`（`4096/rank`）与 `DISPATCH_TOKENS=256` 严重失配**：引发 DeepEP 分块抖动与极端长尾。

---

## 二、 整机拓扑架构与宿主机 `2 MiB THP` / `iommu=pt` 底座契约

```mermaid
flowchart TB
    RTR["离线加固 sglang-router (:8000 · 8C/16G · 1 Active + 1 Standby)<br/>--policy cache_aware --dp-aware --cache-threshold 0.5<br/>--model-path LOCAL + HF_HUB_OFFLINE=1"]

    subgraph HOST_RAM["宿主机匿名 2 MiB THP 内存（物理机 ~1.5 TiB · defrag=defer+madvise · memlock=-1）"]
      ENG["Engram Host Table (layers.1 / 14 · per_rank 分片，不占 /dev/shm)<br/>B1 W4A8: ~95.3 GiB (~11.9 GiB/Rank) ｜ B3 FP8: 189.00 GiB (~23.6 GiB/Rank)"]
    end

    subgraph PCIE_SW["PCIe 5.0 Switch (离峰配置 iommu=pt + 关闭 49 桥 ACS 持久化)"]
      UVA["HIP 独立侧流 PCIe 5.0 UVA 异步预取<br/>Layer 1 与 Layer 0 重叠 (1层窗) · Layer 14 与 Layers 2..13 重叠 (12层窗)"]
    end

    subgraph HSW_MESH["8 × BW1100 (1,152.0 GiB HBM3) · HSW 8×8 1-hop 全互联矩阵"]
      EP8["TP8 · DP8 · EP8 (attn_tp=1, DeepEP + DeepGEMM + LightOp, AITER=0, mem=0.85)<br/>B1: 44.31 GiB/卡 · ~522 GiB 净 KV ｜ B3: 74.87 GiB/卡 · ~288 GiB 净 KV"]
    end

    RTR --> EP8
    ENG <--> UVA <--> EP8
```

**宿主机底座三项硬性契约**：
1. **必开 `2 MiB` 透明大页（THP）、禁同步紧缩 `defrag` 与无限锁定内存**：
   - `cat /sys/kernel/mm/transparent_hugepage/enabled` 必须为 `[always]` 或 `[madvise]`；
   - **`cat /sys/kernel/mm/transparent_hugepage/defrag` 必须为 `[defer+madvise]` 或 `[madvise]`（严禁 `[always]`，否则在 `95–189 GiB` 内存压力下触发同步紧缩引发数百毫秒至秒级 STW 卡顿）**；
   - 容器必传 `--ulimit memlock=-1:-1`（K8s 侧须确保 containerd `LimitMEMLOCK=infinity` + `IPC_LOCK`）且 `HSA_USERPTR_FOR_PAGED_MEM=0`，将 `~95.3 GiB` 表页表项缩减 `512×`。
2. **宿主机物理内存 vs 容器 `cgroup` 内存配额红线**：
   - 现网 BW1100 节点实测物理内存 **`1,506.4 GiB`（`~1.5 TiB`）**（通用裸机最低物理门槛：`B1 ≥ 512 GiB` / 推荐 `≥ 768 GiB`；`B3` 或 `B2-Fixed` 双进程 `≥ 768 GiB` / 推荐 `≥ 1 TiB`）；
   - **智算平台 / K8s 容器配额（防 `cgroup OOM`）**：平台 8 卡默认容器限额 `512Gi` 仅作通用基线，部署 `V4.1` 时 64 线程并行加载 `safetensors` 的 Page Cache + `/dev/shm` + `95.3–189.0 GiB` 不可回收锁页均计入容器 `memory.max`，故生产 K8s Pod 须将 `Guaranteed QoS` 内存调高至 **`B1: 640Gi`**、**`B3: 896Gi–1024Gi`**（若平台硬锁 `512Gi` 无法上调，须将加载 `num_threads` 降至 `16`、`/dev/shm` 缩至 `16Gi`）。
3. **离峰打通 `iommu=pt` + 持久化关闭 PCIe 桥 `ACS`**（消除 IOMMU 翻译锁竞争与 Switch 上行绕回 CPU；下述命令幂等、兼容 Kylin UEFI 与通用 GRUB2/Ubuntu）：
   ```bash
   # 1) 幂等写入 iommu=pt（需维护窗口重启，重启后用 grep -qw iommu=pt /proc/cmdline 核验）
   if ! grep -qw "iommu=pt" /etc/default/grub; then
     sudo cp -a /etc/default/grub /etc/default/grub.bak
     sudo sed -i 's/^GRUB_CMDLINE_LINUX="/GRUB_CMDLINE_LINUX="iommu=pt /' /etc/default/grub
     if [ -f /boot/efi/EFI/kylin/grub.cfg ]; then
       sudo grub2-mkconfig -o /boot/efi/EFI/kylin/grub.cfg
     elif [ -f /boot/grub2/grub.cfg ]; then
       sudo grub2-mkconfig -o /boot/grub2/grub.cfg
     elif command -v update-grub >/dev/null 2>&1; then
       sudo update-grub
     fi
   fi

   # 2) 关闭 PCIe Switch 桥 ACS（注: setpci 掉电/重启失效，生产必须封装为 systemd oneshot 开机服务并限定在 GPU PCIe 子树）
   for bdf in $(lspci -d "*:*:0604" | awk '{print $1}'); do
     sudo setpci -v -s "$bdf" ECAP_ACS+0x6.w=0000 || true
   done
   ```

---

## 三、 `1024` 二进制 HBM3 + 宿主机 THP 联合精确账本

### 3.1 单卡 `144.0 GiB` 与整机 `1,152.0 GiB` 显存/内存全科目账本

> **为何 `0102b` 静态工作区低于 `0102a`（`21.5–22.55 GiB`）**：① `0102b` 显式传入 `--cuda-graph-backend-prefill disabled`，仅捕获 Decode HIP Graph（省去 Prefill 静态图显存）；② `ROCSHMEM_HEAP_SIZE (2.96 GiB/Rank)` 计在静态外非静态余量中；③ `SGLANG_DSV41_PAGED_MQA_LOGITS_FREE_MEM_FRACTION=0.05` 按**剩余可用显存（Free Mem）的 5%** 计算（`B1: ~4.57 GiB`、`B3: ~3.03 GiB`、`B2-Fixed: ~2.87 GiB`），下文估算净 KV 待首启后以 `/get_server_info` 的 `max_total_num_tokens` 核正。

| 资源科目（二进制 `1 GiB = 1024^3 B`） | 方案 **B1** (`W4A8+THP`, 默认 `mem=0.85` / 调优上限 `0.89`) | 方案 **B3** (`FP8+THP`, `mem=0.85`) | 方案 **B2-Fixed** (`4卡容灾`, `mem=0.85`) |
| :--- | ---: | ---: | ---: |
| **单卡物理 HBM3 总量** | `144.00 GiB` | `144.00 GiB` | `144.00 GiB` |
| **静态分配预算 (`mem_fraction_static`)** | **`122.40 GiB`**（`0.89` 上限 `128.16 GiB`） | `122.40 GiB` | `122.40 GiB` |
| **其中：单卡物理权重（含 `9.93 GiB` 非路由复制）** | **`44.31 GiB`**（`34.38 + 9.93`） | **`74.87 GiB`**（`64.94 + 9.93`） | `78.68 GiB`（`68.75 + 9.93`） |
| **其中：Decode 图 + DeepEP/激活 + `5% Free` Paged MQA** | `12.87 GiB`（`8.30 + 4.57`） | `11.53 GiB`（`8.50 + 3.03`） | `10.88 GiB`（`8.01 + 2.87`） |
| **其中：单卡净可用 KV Cache 池** | **`65.22 GiB`**（`0.89` 上限 `70.98 GiB`） | **`36.00 GiB`** | `32.84 GiB` |
| **整机有效独立 KV 显存** | **`521.76 GiB`**（8 独立 Rank；`0.89` 为 `567.84 GiB`） | **`288.00 GiB`**（8 独立 Rank） | `131.36 GiB`/4卡 |
| **非静态余量（含 `ROCSHMEM 2.96 GiB/Rank` + 32L ViT 瞬态）** | **`21.60 GiB`**（`0.89` 仅余 `15.84 GiB` 逼近红线） | `21.60 GiB` | `21.60 GiB` |
| **宿主机 `2 MiB THP` / K8s Pod 配额 / `/dev/shm`** | **`~95.3 GiB`** / **`640Gi`** / `≤ 64 GiB` | **`189.00 GiB`** / **`896Gi–1024Gi`** / `≤ 64 GiB` | `~95.3 GiB`/进程 / `384Gi` / `≤ 32 GiB` |

### 3.2 双口径有效 KV 总 Token 池与 `32K–256K` KV 池温驻留会话上限（统一 `mem=0.85` 基准）

- **B1 整机有效池（`mem=0.85`, `521.76 GiB`）**：上游 FP4 极限口径（`~890 B/tok`）达 `> 610M tokens`；按海光 `sglang-das` 运行时（保守上限 `3.60 KiB/tok` ~ 乐观下界 `2.25 KiB/tok`）核算为 **`152.0M ~ 243.2M tokens`**（纯文本 Wave 调优至 `mem=0.89` 时可达 `165.4M ~ 264.6M tokens`）。
- **B3 整机有效池（`mem=0.85`, `288.00 GiB`）**：海光运行时核算为 **`83.9M ~ 134.2M tokens`**（单张 `1080p` 截图最多仅占 `1,024` 视觉 tokens，对长窗并发影响 `< 1.6%`）。
- **B2-Fixed 4 卡有效池（`mem=0.85`, `131.36 GiB`）**：海光运行时核算为 **`38.3M ~ 61.2M tokens/4卡`**。

| 等效会话上下文（KV 池 `85%` 温驻留上限；单步活跃受 `mrr` 约束） | **B1**（保守 `3.60 KiB/tok`, `mem=0.85`） | **B1**（乐观下界 `2.25 KiB/tok`, `mem=0.85`） | **B3 (`FP8+THP`)**（保守 `3.60 KiB/tok`） | **B2-Fixed (`4卡`)**（保守 `3.60 KiB/tok`） |
| :--- | ---: | ---: | ---: | ---: |
| **`32K`（常规 Agent / 工具路由 + 4 图）** | **`≥ 3,942 路`** | `≥ 6,307 路`（`0.89` 达 `6,864`） | **`≥ 2,176 路`** | `≥ 992 路`/4卡 |
| **`64K`（多文件重构 + 多轮 UI 走查）** | **`≥ 1,971 路`** | `≥ 3,153 路` | **`≥ 1,088 路`** | `≥ 496 路`/4卡 |
| **`128K`（长程自主终端 Agent）** | **`≥ 985 路`** | `≥ 1,576 路` | **`≥ 544 路`** | `≥ 248 路`/4卡 |
| **`256K`（`262,144` 满窗全仓走查）** | **`≥ 492 路`**（活跃槽 `mrr=64`） | `≥ 788 路` | **`≥ 272 路`**（`mrr=64`） | `≥ 124 路`/4卡（`mrr=16`） |

---

## 四、 第一性原理闭式三层 Roofline 方程、`Engram` 预取机理与性能目标

### 4.1 `E=384, Top-6` 访存方程与 `Engram` 侧流异步预取重叠分析

1. **精确去重专家访存**：主干 `40` 层（$K/E = 6/384 = 1/64 = 1.5625\%$）与 `3` 层 MTP（$3/128 = 2.34375\%$）在整机验证批 $M = C \cdot (b + 1)$ 下的单卡去重路由权重访存为：

   $$W_{\text{routed,card}}(M) = \frac{W_{\text{main}}}{8}\left[1 - \left(1 - \frac{6}{384}\right)^{M}\right] + \frac{W_{\text{mtp}}}{8}\left[1 - \left(1 - \frac{3}{128}\right)^{M}\right]$$

   其中 `B1 (W4A8)` 单卡主干+MTP 路由上限为 **`34.38 GiB/卡`**（$W_{\text{main}}=268.18, W_{\text{mtp}}=6.82$），`B3 (FP8)` 为 **`64.94 GiB/卡`**（$W_{\text{main}}=506.81, W_{\text{mtp}}=12.67$）。纯文本解码活跃非路由读取为 **`~7.86 GiB`**（已扣除不参与纯文本解码的 `0.77 GiB` 空闲 ViT 与 `~1.30 GiB` 冷词表行）。

2. **`Engram` 侧流异步 PCIe 5.0 UVA 预取物理边界**：`Engram` 查表索引由输入 Token ID 的 `2/3/4-gram` 哈希在 Layer 0 前即确定，运行时经独立 HIP 侧流异步拉取——需严格区分两层重叠窗与工况差异：
   - **`layers.1.engram`** 仅有 **`Embed + Layer 0` 共 1 层计算隐藏窗**（低并发仅 `0.5–1.0 ms`），**`layers.14.engram`** 拥有 **`Layers 2..13` 共 12 层隐藏窗**；
   - **Decode 稳态 vs 冷 Prefill 突发**：Decode 64 路验证净荷仅数 MiB，而 `chunk=8192` 冷 Prefill 单块触发 `65K` 次小粒度随机 Host DRAM PCIe TLP 读；
   - 残余暴露延迟目标 $T_{\text{engram,res}} \approx 1.5\text{–}1.8\text{ ms} < 2.0\text{ ms}$ **仅在已完成 `2 MiB THP + defrag=defer+madvise + iommu=pt + 关 ACS + Rank 本地 NUMA 亲和` 的节点上成立**；未整改 `ACS+` 存量节点须以实机测量为准。

3. **完整显式闭式解码周期**（$B_{\text{eff}} = 0.72 \times 2,235.17 = 1,609.33\text{ GiB/s}$）：

   $$T_{\text{cycle}}(M) = \frac{7.86\text{ GiB} + W_{\text{routed,card}}(M) + B_{\text{KV,card}}(C, L)}{1,609.33\text{ GiB/s}} + T_{\text{draft}}(b) + T_{\text{tile+sync}}(M) + T_{\text{engram,res}}$$

   **显式标定参数**：`b=3` 档（`C=1,2,16`）取 $\alpha = 2.75 / 2.75 / 2.65$、$T_{\text{draft}}=19.5\text{ ms}$、$T_{\text{tile+sync}}=27.0 + 0.14M\text{ ms}$、$T_{\text{engram,res}}=1.5\text{ ms}$；`b=2` 档（`C=32,64`）取 $\alpha = 2.45 / 2.40$、$T_{\text{draft}}=14.5\text{ ms}$、$T_{\text{tile+sync}}=25.0 + 0.15M\text{ ms}$、$T_{\text{engram,res}}=1.8\text{ ms}$。在 `C=64 (b=2)` 下，`B3` 单卡路由多读 `+29.10 GiB`（纯 HBM3 多 `+18.09 ms/步` ÷ `2.40` = **`+7.54 ms/tok`**），严格体现高并发下的真实带宽差值。

### 4.2 Prefill（含多模态视觉缓存）与 Decode（`C=1..64`）三层性能目标全表

| 工况与并发（`8 × 144.0 GiB` 整机） | **方案 B1 (`1×TP8·DP8·EP8 W4A8+THP`)** | **方案 B3 (`1×TP8·DP8·EP8 FP8+THP`)** | 物理瓶颈与收益锚点 |
| :--- | :--- | :--- | :--- |
| **Prefill `4K C=1` 冷（端到端 / 算力下界）｜`85%` 热** | **目标 `0.18–0.25 s`**（下界 `0.04–0.06 s`）｜`0.04 s` | 目标 `0.20–0.28 s`（下界 `0.05–0.07 s`）｜`0.04 s` | 区分纯 GEMM 算力下界与含调度/分词的端到端延迟 |
| **Prefill `64K C=1` 冷 / `85%` 热** | **`1.65 s`（`1.50~2.20 s`）** / **`0.28 s`** | `1.70 ~ 2.30 s` / `0.30 s` | `8.0B` 非对称预填充 + 稀疏 FlashMLA |
| **Prefill `105K C=16` 冷 / `85%` 热** | **`14.5 ~ 18.5 s`** / **`0.25 ~ 0.60 s`** | `15.0 ~ 19.5 s` / `0.28 ~ 0.65 s` | 8 路并行注意力彻底消除串行排队 |
| **Prefill `256K C=1` 冷 / `85%` 热** | **`8.20 s`（`7.50~10.8 s`）** / **`1.30 s`** | `8.50 ~ 11.2 s` / `1.35 s` | `CSA2` 压缩有效抑制超长窗平方膨胀 |
| **多模态 `1080p` UI 图 + `16K` (`C=1`)** | 首轮 **`0.38 ~ 0.55 s`** / 第 2 轮 **`0.09 ~ 0.14 s`（快 `3.8×`）** | 同左 | 32 层 ViT 仅 `~120 ms`，次轮视觉 RadixCache 跳过 |
| **Decode `4K C=1`** (`b=3`) | `UB 443` ｜ **稳态 `50.3 / 19.9 ms`**（E2E `~43–47`） | `UB 372` ｜ 稳态 `49.3 / 20.3 ms` | 低并发单步仅激活极少量专家，B1/B3 延迟接近 |
| **Decode `4K C=2`** (`b=3`) | `UB 738` ｜ **稳态 `97.1 / 20.6 ms`** | `UB 566` ｜ 稳态 `93.5 / 21.4 ms` | 单步延迟几乎不随低并发增长 |
| **Decode `4K C=16`** (`b=3`) | `UB 2,287` ｜ **稳态 `561.4 / 28.5 ms`**（`70.2 tok/s/卡`，E2E `~440–485`） | `UB 1,383` ｜ 稳态 `483.4 / 33.1 ms` | `384E Top-6` 极低重叠率释放高效率区，反超 `V4 A2` |
| **Decode `4K C=32`** (`b=2`) | `UB 3,625` ｜ **稳态 `1,012.7 / 31.6 ms`**（E2E `~780–860`，**较 `v1` `155.9` 提速 `5.0×–5.5×`**） | `UB 2,149` ｜ 稳态 `851.1 / 37.6 ms` | 根除 `v1` 四缺陷后吞吐实现数量级跃升 |
| **Decode `4K C=64`** (`b=2`) | `UB 6,075` ｜ **稳态 `1,612.1 / 39.7 ms`**（`201.5 tok/s/卡`，E2E `~1,260–1,400`） | `UB 3,542` ｜ 稳态 **`1,353.1 / 47.3 ms`**（`169.1 tok/s/卡`） | B1 凭 `34.38 GiB/卡` 薄路由专家达成 `+7.6 ms/tok` 带宽优势 |
| **Decode `105K` 热解码 `C=16`** (`b=3`) | **稳态 `559.4 / 28.6 ms`**（较 `4K` 退化 **`< 0.4%`**） | 稳态 `481.9 / 33.2 ms` | `CSA2` 4 层 KV 令超长程解码带宽税趋近于零 |

---

## 五、 `sf_b075-dpskv4` 加固容器、参数化 Worker、离线 Router 与 8 卡 K8s 清单

### 5.1 宿主机前置快检与非特权容器拉起脚本（`/dev/mkfd` + `2 MiB THP/defrag` 核验 + NVMe JIT 缓存）

```bash
#!/usr/bin/env bash
# 文件名: docker_run_dsv41_1214_bw1100.sh
# 注: --trust-remote-code 执行模型目录内自定义代码，离线入网前须先校验权重目录 SHA256SUMS 并以只读 (:ro) 挂载。
set -euo pipefail

export MODEL_DIR="${MODEL_DIR:-/models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram}"
export JIT_CACHE_DIR="${JIT_CACHE_DIR:-/data/cache/dsv41_jit_cache}"
export WORKER_IMAGE="${WORKER_IMAGE:-<internal-registry>/hygon/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4}"

[[ "$WORKER_IMAGE" != *"<internal-registry>"* ]] || { echo "[FATAL] 请设置真实的 WORKER_IMAGE 地址" >&2; exit 1; }
test -d "$MODEL_DIR" || { echo "[FATAL] MODEL_DIR 不存在: $MODEL_DIR" >&2; exit 1; }
test -c /dev/kfd     || { echo "[FATAL] /dev/kfd 缺失" >&2; exit 1; }

# 宿主机启动前快检: 端口空闲 / gfx938 卡型 / 权重分片零缺失 / 2 MiB THP + defrag
ss -lntp 2>/dev/null | grep -E ':8000|:8001|:29000' && { echo "[WARN] 8000/8001/29000 端口存在占用，请确认无冲突" >&2; } || true
rocminfo 2>/dev/null | grep -E 'Name:|gfx938' | head -n 6 || true
if [[ -f "${MODEL_DIR}/model.safetensors.index.json" ]]; then
  python3 - "$MODEL_DIR" << 'PY'
import json, os, sys
d = sys.argv[1]
idx = json.load(open(os.path.join(d, "model.safetensors.index.json")))
files = sorted(set(idx["weight_map"].values()))
missing = [f for f in files if not os.path.isfile(os.path.join(d, f))]
assert not missing, f"权重分片缺失 ({len(missing)}): {missing[:5]}"
print(f"[PREFLIGHT PASS] shards={len(files)} complete")
PY
fi

grep -E '\[always\]|\[madvise\]' /sys/kernel/mm/transparent_hugepage/enabled >/dev/null || {
  echo "[WARN] 宿主机未启用 2 MiB THP，请执行: echo always | sudo tee /sys/kernel/mm/transparent_hugepage/enabled" >&2
}
grep -E '\[defer\+madvise\]|\[madvise\]' /sys/kernel/mm/transparent_hugepage/defrag >/dev/null || {
  echo "[WARN] 建议避免 THP defrag=always 诱发 STW 停顿: echo defer+madvise | sudo tee /sys/kernel/mm/transparent_hugepage/defrag" >&2
}

mkdir -p "${JIT_CACHE_DIR}/deepgemm" "${JIT_CACHE_DIR}/triton"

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

### 5.2 容器内 Worker 一键参数化启动脚本（兼容 `B1 / B3 / B2_FIXED` + 双重越界守卫 + 快速失败解析器探测）

```bash
#!/usr/bin/env bash
# 文件名: start_dsv41_1214_worker.sh
# DEPLOY_PROFILE=B1       (默认主力: 8卡 W4A8 + THP, mem=0.85 [纯文本调优上限 0.89], chunk=8192, mrr=64, b=3 [C>=32 重启切 2])
# DEPLOY_PROFILE=B3       (精度上限: 8卡 FP8 + THP, 需 RAM>=768GiB / Pod>=896Gi, mem=0.85, chunk=8192, b=2)
# DEPLOY_PROFILE=B2_FIXED (4卡坏卡容灾: 4卡 W4A8 + THP, mem=0.85, chunk=8192, DISPATCH=2048, mrr=16, b=2, 支持 GPU_IDS/NUMA_NODE)
# 注: 1214 sf_b075 栈按 1223 规范统一要求 DISPATCH_TOKENS >= max(chunk/dp, ceil(mrr/dp)*(b+1))，与 0731 栈仅约束 Decode 不同。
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

# 单机 rocSHMEM / DeepEP 通信参数 (DISPATCH_TOKENS 必须 >= max(chunk/dp, verify_slots))
export ROCSHMEM_DISABLE_HDP_FLUSH=1
export ROCSHMEM_HEAP_SIZE=3173741824
export ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK="${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK:-2048}"

# 严禁开启与 V4.1 冲突的 AITER 路径
export SGLANG_OPT_SWIGLU_CLAMP_FUSION=false
export SGLANG_USE_AITER=0 SGLANG_USE_AITER_AG=0 SGLANG_ROCM_USE_AITER_MOE=0
export SGLANG_KVALLOC_KERNEL=0 HSA_USERPTR_FOR_PAGED_MEM=0

# Engram Host Table 匿名主机大页卸载 (锁定 sglang-das 0.5.18 栈；升级上游 SGLang >=1.0 须移除并改用 --engram-config '{"placement":"cpu"}')
export SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE=1
export SGLANG_DSV41_ENGRAM_HOST_TABLE_LAYOUT=per_rank
export SGLANG_HCU_OPT_ENGRAM_GATE=1
# 若启动日志提示缺失 Rust TreeCore 扩展，导出: export SGLANG_UNIFIED_RADIX_TREE_CORE_BACKEND=python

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

MODEL_PATH="${MODEL_PATH:-/models/dsv41}"
test -d "$MODEL_PATH" || { echo "[FATAL] MODEL_PATH 不存在: $MODEL_PATH" >&2; exit 1; }

case "$DEPLOY_PROFILE" in
  B1)
    export SGLANG_HCU_ENABLE_DSV41_W4A8_ENGRAM_LOAD_OPTIMIZATION=1
    export SGLANG_USE_W4A8_MASKED_HIPC=1 SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1
    TP_SIZE="${TP_SIZE:-8}"; DP_SIZE="${DP_SIZE:-8}"; EP_SIZE="${EP_SIZE:-8}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.85}"   # 默认 0.85 留足 21.6 GiB 非静态余量；纯文本压测可寻优至 0.89
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-64}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-3}"          # 静态参数；高并发 C>=32 池直接设为 2 重启
    ;;
  B3)
    export SGLANG_HCU_ENABLE_DSV41_W4A8_ENGRAM_LOAD_OPTIMIZATION=0
    export SGLANG_USE_W4A8_MASKED_HIPC=0 SGLANG_USE_W4A8_CONTIGUOUS_HIPC=0
    export SGLANG_USE_FP8_W8A8_MOE=1 SGLANG_USE_DEEPGEMM_MOE=1
    MEM_GIB=$(awk '/MemTotal/ {printf "%d", $2/1048576}' /proc/meminfo)
    [[ "$MEM_GIB" -ge 750 ]] || { echo "[FATAL] B3 (FP8+THP) 要求宿主机 RAM >= 768 GiB，当前仅 ${MEM_GIB} GiB" >&2; exit 1; }
    if [[ -f "${MODEL_PATH}/config.json" ]] && grep -qi 'w4a8\|int4' "${MODEL_PATH}/config.json"; then
      echo "[FATAL] B3 模式检测到 W4A8/INT4 权重，请切换 MODEL_PATH 至 1214-Channel-FP8 目录" >&2; exit 1
    fi
    TP_SIZE="${TP_SIZE:-8}"; DP_SIZE="${DP_SIZE:-8}"; EP_SIZE="${EP_SIZE:-8}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.85}"
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-64}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"
    ;;
  B2_FIXED)
    export SGLANG_HCU_ENABLE_DSV41_W4A8_ENGRAM_LOAD_OPTIMIZATION=1
    export SGLANG_USE_W4A8_MASKED_HIPC=1 SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1
    # 坏卡隔离：裸机传入 GPU_IDS=4,5,6,7 NUMA_NODE=1 绕开故障 Socket；K8s 下未设 GPU_IDS 则沿用设备插件注入值
    if [[ -n "${GPU_IDS:-}" ]]; then
      export HIP_VISIBLE_DEVICES="${GPU_IDS}"
      export CUDA_VISIBLE_DEVICES="${GPU_IDS}"
    fi
    TP_SIZE="${TP_SIZE:-4}"; DP_SIZE="${DP_SIZE:-4}"; EP_SIZE="${EP_SIZE:-4}"
    CHUNKED_PREFILL_SIZE="${CHUNKED_PREFILL_SIZE:-8192}"
    MEM_FRACTION_STATIC="${MEM_FRACTION_STATIC:-0.85}"
    MAX_RUNNING_REQUESTS="${MAX_RUNNING_REQUESTS:-16}"
    DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-2}"
    ;;
  *)
    echo "[FATAL] 未知 DEPLOY_PROFILE=$DEPLOY_PROFILE (仅支持 B1 / B3 / B2_FIXED)" >&2; exit 1 ;;
esac

WORKER_HOST="${WORKER_HOST:-127.0.0.1}"                  # 同机前置 Router 默认 127.0.0.1 隔离管理面；K8s 跨 Pod 设 0.0.0.0 并配 NetworkPolicy
PORT="${PORT:-8001}"
SERVED_NAME="${SERVED_NAME:-deepseek-v4.1-flash-1214}"
CONTEXT_LENGTH="${CONTEXT_LENGTH:-262144}"
CUDA_GRAPH_MAX_BS_DECODE="${CUDA_GRAPH_MAX_BS_DECODE:-64}"
DSPARK_ENABLED="${DSPARK_ENABLED:-1}"
LOADER_THREADS="${LOADER_THREADS:-64}"                   # 若 K8s 容器硬限 512Gi，降至 16 控加载期 Page Cache 峰值

# 双重前置越界守卫（Prefill 单 Rank 分块 + Decode 验证槽位 + Decode Graph 桶上限）
PER_RANK_CHUNK=$(( CHUNKED_PREFILL_SIZE / DP_SIZE ))
[[ "$PER_RANK_CHUNK" -le "$SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK" ]] || {
  echo "[FATAL] 单 Rank 分块 (${PER_RANK_CHUNK}) > DISPATCH_TOKENS (${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK})" >&2; exit 1
}

SPEC_ARGS=()
SPEC_MULT=1
if [[ "$DSPARK_ENABLED" == "1" ]]; then
  [[ "$DSPARK_BLOCK_SIZE" -ne 5 ]] || { echo "[FATAL] 严禁使用 DSPARK_BLOCK_SIZE=5" >&2; exit 1; }
  SPEC_MULT=$(( DSPARK_BLOCK_SIZE + 1 ))
  SPEC_ARGS=(
    --speculative-algorithm DSPARK --speculative-dspark-block-size "$DSPARK_BLOCK_SIZE"
    --speculative-moe-a2a-backend deepep --speculative-moe-runner-backend deep_gemm
  )
fi

PER_RANK_MRR=$(( (MAX_RUNNING_REQUESTS + DP_SIZE - 1) / DP_SIZE ))
VERIFY_SLOTS=$(( PER_RANK_MRR * SPEC_MULT ))
[[ "$VERIFY_SLOTS" -le "$CUDA_GRAPH_MAX_BS_DECODE" ]] || {
  echo "[FATAL] Decode 验证槽位 (${VERIFY_SLOTS}) > CUDA_GRAPH_MAX_BS_DECODE (${CUDA_GRAPH_MAX_BS_DECODE})" >&2; exit 1
}
[[ "$VERIFY_SLOTS" -le "$SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK" ]] || {
  echo "[FATAL] Decode 验证槽位 (${VERIFY_SLOTS}) > DISPATCH_TOKENS (${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK})" >&2; exit 1
}

# 条件挂接 deepep_IntraConfig.json（消除 §5.1 死挂载）
DEEPEP_ARGS=()
[[ -s /etc/sglang/deepep_IntraConfig.json ]] && DEEPEP_ARGS=(--deepep-config /etc/sglang/deepep_IntraConfig.json)

# 自动探测镜像内注册的 V4.1 解析器名称（精准匹配带空格 <｜DSML｜invoke> 标签；未命中时打印诊断并快速失败）
detect_parser() {
  local kind="$1"; shift
  python3 - "$kind" "$@" << 'PY'
import sys
kind, candidates = sys.argv[1], sys.argv[2:]
try:
    if kind == "reasoning":
        from sglang.srt.parser.reasoning_parser import ReasoningParser
        reg = set(getattr(ReasoningParser, "DetectorMap", {}).keys())
    else:
        from sglang.srt.function_call.function_call_parser import FunctionCallParser
        reg = set(getattr(FunctionCallParser, "ToolCallParserEnum", {}).keys())
except Exception as exc:
    print(f"[FATAL] 导入 {kind} 解析器注册表失败: {exc}", file=sys.stderr)
    sys.exit(1)
for c in candidates:
    if c in reg:
        print(c); sys.exit(0)
if "auto" in reg:
    print("auto"); sys.exit(0)
print(f"[FATAL] 未命中 {kind} 解析器候选 {candidates}，镜像已注册列表: {sorted(reg)}，请显式传参", file=sys.stderr)
sys.exit(1)
PY
}
REASONING_PARSER="${REASONING_PARSER:-$(detect_parser reasoning deepseek-v41 deepseek_v41 deepseek-v4)}"
TOOL_CALL_PARSER="${TOOL_CALL_PARSER:-$(detect_parser tool deepseek-v41 deepseek_v41 deepseekv41 deepseekv4)}"

NUMA_PREFIX=()
if [[ -n "${NUMA_NODE:-}" ]] && command -v numactl >/dev/null 2>&1 && numactl --cpunodebind="$NUMA_NODE" --membind="$NUMA_NODE" true 2>/dev/null; then
  NUMA_PREFIX=(numactl "--cpunodebind=${NUMA_NODE}" "--membind=${NUMA_NODE}")
fi

exec "${NUMA_PREFIX[@]}" sglang serve \
  --model-path "$MODEL_PATH" --served-model-name "$SERVED_NAME" \
  --model-loader-extra-config "{\"enable_multithread_load\": true,\"num_threads\": ${LOADER_THREADS}}" \
  --tp-size "$TP_SIZE" --dp-size "$DP_SIZE" --ep-size "$EP_SIZE" \
  --enable-dp-attention --enable-dp-lm-head \
  --host "$WORKER_HOST" --port "$PORT" --trust-remote-code \
  --context-length "$CONTEXT_LENGTH" --chunked-prefill-size "$CHUNKED_PREFILL_SIZE" \
  --mem-fraction-static "$MEM_FRACTION_STATIC" --cpu-offload-gb 0 \
  --dist-timeout 1800 --watchdog-timeout 600 \
  --max-running-requests "$MAX_RUNNING_REQUESTS" \
  --cuda-graph-backend-prefill disabled --cuda-graph-max-bs-decode "$CUDA_GRAPH_MAX_BS_DECODE" \
  --moe-runner-backend deep_gemm --moe-a2a-backend deepep --deepep-mode auto "${DEEPEP_ARGS[@]}" \
  "${SPEC_ARGS[@]}" \
  --reasoning-parser "$REASONING_PARSER" --tool-call-parser "$TOOL_CALL_PARSER" \
  --enable-metrics --enable-cache-report
```

### 5.3 离线加固 `sglang-router` 与 8 卡整机 K8s `Recreate` 编排

```bash
#!/usr/bin/env bash
# 文件名: start_dsv41_sgl_router.sh
# 强制挂本地权重只读目录 + HF_HUB_OFFLINE=1 + --model-path / --tokenizer-path (根治离线 sglang#29764 120s 假死)
# 多模态 64 路高分图 base64 转发配额上调至 8C/16G；双机合池推荐 1 Active + 1 Standby（双活须网关按 X-Session-Id 一致性哈希防前缀树分裂）
set -euo pipefail

export MODEL_DIR="${MODEL_DIR:-/models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram}"
export ROUTER_IMAGE="${ROUTER_IMAGE:-<internal-registry>/hygon/sglang-router:v0.3.2}"
[[ "$ROUTER_IMAGE" != *"<internal-registry>"* ]] || { echo "[FATAL] 请设置真实的 ROUTER_IMAGE 地址" >&2; exit 1; }
test -d "$MODEL_DIR" || { echo "[FATAL] MODEL_DIR 不存在: $MODEL_DIR" >&2; exit 1; }

unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
docker run -d --name dsv41-sgl-router \
  --restart unless-stopped --network host --cpus 8 --memory 16g \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 \
  -e http_proxy="" -e https_proxy="" -e HTTP_PROXY="" -e HTTPS_PROXY="" \
  -v "${MODEL_DIR}:/models/dsv41:ro" \
  "$ROUTER_IMAGE" \
  --host 0.0.0.0 --port 8000 \
  --model-path /models/dsv41 --tokenizer-path /models/dsv41 \
  --worker-urls "http://127.0.0.1:8001" \
  --policy cache_aware --dp-aware --cache-threshold 0.5 \
  --balance-abs-threshold 4 --balance-rel-threshold 1.5 \
  --eviction-interval 60 --max-tree-size 67108864 \
  --request-timeout-secs 3600 --prometheus-port 29000
```

```yaml
# k8s_dsv41_1214_fullnode.yaml (8 卡独占整机模板 + Headless Service；强制 strategy.type: Recreate + Guaranteed QoS)
# 前置核验: (1) 宿主机物理内存现网实测 ~1.5 TiB，本模板将容器配额从平台默认 512Gi 调至 B1=640Gi (B3 请调至 896Gi~1024Gi 并同步替换 volumes.model.hostPath 为 FP8 目录)；
#           (2) 若集群硬锁 512Gi 无法上调，设 memory=512Gi、dshm.sizeLimit=16Gi、环境变量 LOADER_THREADS=16；
#           (3) 确认设备插件已注入 /dev/mkfd（否则需 hostPath CharDevice 补挂）且宿主机 containerd 已配置 LimitMEMLOCK=infinity（95~189 GiB hipHostRegister 硬依赖）；
#           (4) 资源键 dcu-bw1100 按智算平台实际设备插件名替换；跨 Pod 须配 NetworkPolicy 仅放行 Router/监控访问 8001。
apiVersion: v1
kind: Service
metadata:
  name: dsv41-1214-tp8dp8ep8-headless
spec:
  clusterIP: None
  selector:
    app: dsv41-1214-tp8dp8ep8
  ports:
    - name: http
      port: 8001
      targetPort: 8001
---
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
        routing-pool: dp8ep8-1214
    spec:
      terminationGracePeriodSeconds: 300
      containers:
        - name: sglang-worker
          image: <internal-registry>/hygon/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4
          command: ["bash", "-lc", "DEPLOY_PROFILE=B1 WORKER_HOST=0.0.0.0 /workspace/start_dsv41_1214_worker.sh"]
          ports:
            - name: http
              containerPort: 8001
          securityContext:
            capabilities:
              add: ["SYS_PTRACE", "SYS_NICE", "IPC_LOCK"]
            seccompProfile:
              type: Unconfined
          resources:
            requests: { cpu: "128", memory: "640Gi", dcu-bw1100: "8" } # B3 调至 896Gi~1024Gi；资源键按平台替换
            limits:   { cpu: "128", memory: "640Gi", dcu-bw1100: "8" } # Guaranteed QoS
          lifecycle:
            preStop:
              exec: { command: ["sh", "-c", "sleep 15"] }
          startupProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 10
            failureThreshold: 180 # 30 分钟冷启保护，覆盖首次 Triton/DeepGEMM 冷编译 + 95~189 GiB THP 注册
          readinessProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 10
            timeoutSeconds: 5
          livenessProbe:
            httpGet: { path: /health, port: 8001 }
            periodSeconds: 20
            timeoutSeconds: 10
            failureThreshold: 5
          volumeMounts:
            - { name: scripts, mountPath: /workspace, readOnly: true }
            - { name: dshm, mountPath: /dev/shm }
            - { name: hyhal, mountPath: /opt/hyhal, readOnly: true }
            - { name: local-hyhal, mountPath: /usr/local/hyhal, readOnly: true }
            - { name: model, mountPath: /models/dsv41, readOnly: true }
            - { name: dg-cache, mountPath: /root/.cache/deep_gemm }
            - { name: triton-cache, mountPath: /root/.triton/cache }
      volumes:
        - name: scripts
          configMap: { name: dsv41-1214-scripts, defaultMode: 0755 }
        - { name: dshm, emptyDir: { medium: Memory, sizeLimit: 64Gi } }
        - { name: hyhal, hostPath: { path: /opt/hyhal, type: Directory } }
        - { name: local-hyhal, hostPath: { path: /usr/local/hyhal, type: DirectoryOrCreate } }
        # 切换 DEPLOY_PROFILE=B3 时同步将下方 hostPath 替换为 1214-Channel-FP8 目录
        - { name: model, hostPath: { path: /models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram, type: Directory } }
        - { name: dg-cache, hostPath: { path: /data/cache/dsv41_jit_cache/deepgemm, type: DirectoryOrCreate } }
        - { name: triton-cache, hostPath: { path: /data/cache/dsv41_jit_cache/triton, type: DirectoryOrCreate } }
```

---

## 六、 `V4.1-Flash` 6 合 1 多模态与并行工具 Gate-0 探针、`evalscope` 精度回归与秒级逃生表

### 6.1 纯 Python 标准库 6 合 1 零依赖 Gate-0 冒烟探针（思考链防截断 + 视觉命中校验 + 后置 8-Rank 极差）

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
    ch = data["choices"][0]
    msg = ch["message"]
    fr = ch.get("finish_reason")
    assert fr != "length", (
        f"思考链耗尽 max_tokens 截断: finish_reason={fr}, "
        f"rc_len={len(msg.get('reasoning_content') or '')}, ct={msg.get('content')!r}"
    )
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

# [1/6] Router /readiness 与 Worker 生效指纹硬断言（拦截 b=5 / 错 ctx / 缺 DeepEP）
st_r, _, _ = req_json(PORT, "GET", "/readiness")
assert st_r == 200, f"Router /readiness 异常: {st_r}"
st_i, info, _ = req_json(WORKER_PORT, "GET", "/get_server_info")
assert st_i == 200 and isinstance(info, dict), f"/get_server_info 异常: {st_i}"
assert info.get("context_length") == 262144, f"context_length 异常: {info.get('context_length')}"
assert info.get("moe_a2a_backend") == "deepep", f"moe_a2a_backend 异常: {info.get('moe_a2a_backend')}"
assert info.get("moe_runner_backend") == "deep_gemm", f"moe_runner_backend 异常: {info.get('moe_runner_backend')}"
blk = info.get("speculative_dspark_block_size")
if info.get("speculative_algorithm"):
    assert blk in (2, 3), f"DSPARK block_size 非法(禁止 5): {blk}"
bs = info.get("cuda_graph_max_bs_decode") or info.get("cuda_graph_max_bs")
assert bs is not None and int(bs) >= 64, f"cuda_graph_max_bs_decode 过小: {bs}"
print(f"[GATE0-1/6 PASS] Router & Worker Fingerprint OK | dp={info.get('dp_size')} b={blk} bs={bs} chunk_eff={info.get('chunked_prefill_size')}")

# [2/6] Router 两轮长前缀 --dp-aware 亲和命中 + 零 </think>/U+FFFD 校验（思考模型 max_tokens=1024）
prefix = "def module_anchor(x: int) -> int:\n    return x * 2\n" * 600
q = {"model": MODEL, "temperature": 0, "max_tokens": 1024,
     "messages": [{"role": "user", "content": prefix + "\n只输出 123*45+678 的整数结果"}]}
o1, _ = chat(q)
o2, _ = chat(q)
ct1 = o1["choices"][0]["message"].get("content") or ""
cached2 = ((o2.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens", 0)
assert "6213" in ct1 and "</think>" not in ct1 and "\ufffd" not in ct1, f"内容/标签异常: {ct1!r}"
assert cached2 > 1000, f"Router 前缀亲和未命中 (cached_tokens={cached2})"
print(f"[GATE0-2/6 PASS] Prefix Affinity & Clean Split | cached_tokens_turn2={cached2}")

# [3/6] 并发异构长短标识符零篡改探针 (拦截 sgl-project/sglang#34189)
tokens = [f"ID_bw1100_dsv41_r{i}_{'a1b2c3d4' * (i + 1)}" for i in range(4)]
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
    futs = [ex.submit(chat, {"model": MODEL, "temperature": 0, "max_tokens": 1024,
                             "messages": [{"role": "user", "content": f"原样精确复述该标识符，不加解释: {tok}"}]})
            for tok in tokens]
    for tok, fut in zip(tokens, futs):
        out, _ = fut.result()
        ct = out["choices"][0]["message"].get("content") or ""
        assert tok in ct, f"标识符篡改 (sgl-project/sglang#34189): expected={tok}, got={ct!r}"
print("[GATE0-3/6 PASS] Concurrent Identifier Fidelity OK (4/4)")

# [4/6] 多模态 1080p PNG 两轮视觉 RadixCache 命中加速探针（移除静默兜底，硬断言视觉 token 命中 >= 500）
img_url = f"data:image/png;base64,{make_1080p_png_b64()}"
mm_msgs = [{"role": "user", "content": [
    {"type": "image_url", "image_url": {"url": img_url}},
    {"type": "text", "text": "简述图中主要色块分布，不超过30字。"},
]}]
m1, dt1 = chat({"model": MODEL, "temperature": 0, "max_tokens": 2048, "messages": mm_msgs})
m1_ct = (m1["choices"][0]["message"].get("content") or "").strip()
assert m1_ct, f"视觉第 1 轮输出为空: {m1}"
mm_msgs.append({"role": "assistant", "content": m1_ct})
mm_msgs.append({"role": "user", "content": "上半部分左侧是什么色系？一句话回答。"})
m2, dt2 = chat({"model": MODEL, "temperature": 0, "max_tokens": 2048, "messages": mm_msgs})
mm_cached = ((m2.get("usage") or {}).get("prompt_tokens_details") or {}).get("cached_tokens", 0)
assert mm_cached >= 500 and (m2["choices"][0]["message"].get("content") or "").strip(), f"视觉次轮缓存未命中或为空: cached={mm_cached}, resp={m2}"
print(f"[GATE0-4/6 PASS] 1080p Multimodal RadixCache OK | turn1={dt1:.2f}s turn2={dt2:.2f}s cached={mm_cached}")

# [5/6] 原生并行 Tool Calling (count >= 2) + 具名 tool_choice (HYGON-AI/sglang-das#721) + 多轮 reasoning_content 回传
tools = [
    {"type": "function", "function": {"name": "check_hbm", "description": "Check HBM",
        "parameters": {"type": "object", "properties": {"node": {"type": "string"}}, "required": ["node"]}}},
    {"type": "function", "function": {"name": "check_thp", "description": "Check 2MiB THP",
        "parameters": {"type": "object", "properties": {"node": {"type": "string"}}, "required": ["node"]}}},
]
o_par, _ = chat({"model": MODEL, "temperature": 0, "max_tokens": 2048, "tools": tools, "tool_choice": "auto",
                 "messages": [{"role": "user", "content": "请同时并行调用 check_hbm 和 check_thp 检查 <bw1100-node-id> 节点。"}]})
tc_par = o_par["choices"][0]["message"].get("tool_calls") or []
assert len(tc_par) >= 2, f"并行工具调用不足 2 路: {o_par}"
o_named, _ = chat({"model": MODEL, "temperature": 0, "max_tokens": 2048, "tools": tools,
                   "tool_choice": {"type": "function", "function": {"name": "check_hbm"}},
                   "messages": [{"role": "user", "content": "检查 <bw1100-node-id> 显存。"}]})
tc_named = o_named["choices"][0]["message"].get("tool_calls") or []
assert len(tc_named) >= 1 and tc_named[0]["function"]["name"] == "check_hbm", f"具名 tool_choice 落入正文 (HYGON-AI/sglang-das#721): {o_named}"
o_fin, _ = chat({"model": MODEL, "temperature": 0, "max_tokens": 2048, "tools": tools, "messages": [
    {"role": "user", "content": "请同时并行调用 check_hbm 和 check_thp 检查 <bw1100-node-id> 节点。"},
    o_par["choices"][0]["message"],
    {"role": "tool", "tool_call_id": tc_par[0]["id"], "content": '{"hbm_pct": 84.2}'},
    {"role": "tool", "tool_call_id": tc_par[1]["id"], "content": '{"thp": "always"}'},
]})
fin_ct = o_fin["choices"][0]["message"].get("content") or ""
assert fin_ct.strip() and "</think>" not in fin_ct and "<｜DSML｜" not in fin_ct, f"多轮续写异常或 DSML 泄漏: {fin_ct!r}"
print(f"[GATE0-5/6 PASS] Parallel Tool Call (n={len(tc_par)}), Named tool_choice & Multi-Turn Reasoning OK")

# [6/6] 流量承压后复核 8-Rank 投机接受率极差（避免零流量前空过）
st_i2, info2, _ = req_json(WORKER_PORT, "GET", "/get_server_info")
assert st_i2 == 200 and isinstance(info2, dict)
ranks = info2.get("internal_states") or []
acc = [float(r["avg_spec_accept_length"]) for r in ranks if isinstance(r, dict) and r.get("avg_spec_accept_length")]
skew = (max(acc) - min(acc)) if len(acc) >= 2 else 0.0
assert skew <= 0.80, f"8-Rank 接受率极差超 P0 红线: {skew:.3f} ({acc})"
print(f"[GATE0-6/6 PASS] Post-Traffic 8-Rank Skew OK | ranks={len(acc)} skew={skew:.3f}")
PY
```

### 6.2 `evalscope` 正式精度回归门禁（思考模型长预算 + 截断率核验）

`DeepSeek-V4.1-Flash-1214` 为思考链模型（`reasoning_content` 与最终答案共享 `max_tokens`），正式精度复测经 Router `8000` 端口执行，统一采用 `temperature=1.0, top_p=0.95` 与充裕输出预算，并强制核验 `finish_reason == "length"` 截断率；若任一分项较海光基线回退 `≥ 2.0 pp`，追加一组直连 `8001`（临时 `--disable-radix-cache`）对照以隔离路由与缓存因素：

```bash
# 1) gsm8k（海光参考基线 98%）
evalscope eval --model deepseek-v4.1-flash-1214 --api-url http://127.0.0.1:8000/v1 --api-key EMPTY \
  --eval-type service --datasets gsm8k --limit 100 --eval-batch-size 8 \
  --generation-config '{"temperature": 1.0, "top_p": 0.95, "max_tokens": 16384}'

# 2) humaneval（海光参考基线 99%；1017-FP8 参考 98%）
evalscope eval --model deepseek-v4.1-flash-1214 --api-url http://127.0.0.1:8000/v1 --api-key EMPTY \
  --eval-type service --datasets humaneval --limit 100 --eval-batch-size 8 \
  --generation-config '{"temperature": 1.0, "top_p": 0.95, "max_tokens": 16384}'

# 3) math_500 Level 3（海光参考基线 98%；1017-FP8 参考 99%）
evalscope eval --model deepseek-v4.1-flash-1214 --api-url http://127.0.0.1:8000/v1 --api-key EMPTY \
  --eval-type service --datasets math_500 --dataset-args '{"math_500": {"subset_list": ["Level 3"]}}' \
  --eval-batch-size 8 --generation-config '{"temperature": 1.0, "top_p": 0.95, "max_tokens": 32768}'
```

### 6.3 `V4.1-Flash` 调用契约、六条 P0 红线与秒级逃生表

- **四条运行契约**：① 开启 `DSPARK` 严禁传 `"return_logprob": true`；② 多轮带 `tools` 会话必须在历史 `assistant` 消息中原样回传 `reasoning_content`；③ 网关按需管控 `reasoning_effort`，防超长思维链挤占并发；④ 面向企业事实知识问答须挂接 RAG 引用校验，补齐 `36.0%` 无幻觉短板。
- **六条 P0 红线（与 [0102 §5.1](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) 完全一致）**：① 单卡 HBM `≤ 92.0%` 且宿主机/容器零新增 `cgroup OOM`；② `S2b 105K TPOT P95 ≤ 50.0 ms`（混批 `r90 ≤ 70.0 ms`）；③ 8-Rank 接受率极差 `≤ 0.80`（绿区 `≤ 0.40`）；④ `num_retracted_reqs` 增量 `≤ 2` 且非偶发错误率 `≤ 0.5%`；⑤ 热前缀命中率 `≥ 75.0%` 且 Router 延迟 `< 2.0 ms`；⑥ `</think>`/`<｜DSML｜`/`U+FFFD`/空正文/`sgl-project/sglang#34189` 篡改 `== 0`，且 `builtin-500-v1` / `evalscope` 智力回退 `≤ 2.0 pp`。

| 现场观测异常现象 | 第一顺位单变量逃生动作（无需重编镜像） |
| :--- | :--- |
| 图捕获 OOM 或运行期单卡 HBM 越过 `92.0%` | 核验 `--context-length 262144`；确保 `MEM_FRACTION_STATIC=0.85`（必要时 `CUDA_GRAPH_MAX_BS_DECODE=32`） |
| 触发 `dispatch_tokens_per_rank` DeepEP 断言崩溃 | 核对 `CHUNKED_PREFILL_SIZE / DP_SIZE <= DISPATCH_TOKENS`，将 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 升至 **`4096`** |
| 启动期报 `hipHostRegister` 失败或容器 OOMKill | 核验 `2 MiB THP` 已开、`defrag=defer+madvise`、`--ulimit memlock=-1:-1`（K8s `LimitMEMLOCK=infinity`）、`HSA_USERPTR_FOR_PAGED_MEM=0`，K8s 调高 Pod 内存至 `640Gi`（B3 `896Gi`）或降 `LOADER_THREADS=16` |
| 8-Rank 接受率极差 `> 0.8` 或 `r90` 混批 `TPOT P95 > 70 ms` | 将 `DSPARK_BLOCK_SIZE` 下调至 **`2`**（需重启）；确认未传 `--disable-radix-cache` 且 Router 已带 `--dp-aware` |
| 启动日志报缺失 Rust `TreeCore` 扩展 | 导出 `SGLANG_UNIFIED_RADIX_TREE_CORE_BACKEND=python` 回退 Python RadixTree 后端并反馈海光 |
| 离线 `sglang-router` `/health` 挂死 `120 s`（`sgl-project/sglang#29764`） | 补齐 `-e HF_HUB_OFFLINE=1`、`unset http_proxy https_proxy` 及本地 `--model-path` / `--tokenizer-path` |
| 输出乱码或 `sgl-project/sglang#34189` 篡改 | 按序二分排查：① `DSPARK_ENABLED=0` → ② 临时 `--disable-radix-cache` → ③ `SGLANG_HCU_FUSED_MHC_BOUNDARY=0` → ④ `SGLANG_USE_LIGHTOP_GROUP_FP8_QUANT=0` |

---

## 七、 下一阶段离线工程包、Study 编排蓝图与证据索引

- **范围边界（Non-Goals）**：本文档仅定义架构、参数与验收标准；可执行离线脚本包、Study YAML 与引擎校验源码改动归属下一阶段工程交付（不涉及跨机 RoCE/IB EP、1M 满窗、PD 分离或上游 SGLang `>=1.0` `--engram-config` 运行时迁移）。
- **`SGLangValidationRule` 源码复用与真实改造点**：
  - `inferbench/adapters/engines/sglang_rules.py`（L144–L161）**已实现** `DP_CHUNK_SCALE_MISMATCH`（`cli_chunk_int != eff_chunk_int * dp_size`，`8192 == 1024 * 8` 已天然通过）；
  - 下一阶段真正需改造的两处源码缺口：① `merge_effective_params`（`sglang_rules.py:52-67`）对 `cli_params` 补调 `normalize_server_info()`，防 Study YAML 传入原生键 `cuda_graph_max_bs_decode`/`speculative_dspark_block_size` 绕过 `CUDA_GRAPH_SLOT_EXCEEDED`；② `DEEP_EP_TOKEN_LIMIT_EXCEEDED`（`sglang_rules.py:135`）将硬编码 `128` 参数化为读取 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK`（`2048`/`4096`），并新增 `DP_CHUNK_EXCEEDS_DEEPEP_DISPATCH` 规则静态拦截 `chunk / dp > DISPATCH_TOKENS`。
- **下一阶段文件变更边界清单**：
  - `Create`: `docs/architecture/inference-optimization/specs/0102b-deepseek-v4.1-flash-bw1100/`（含 `docker_run` / `start_worker` / `start_router` / `k8s_fullnode.yaml` / `gate0_0102b.py` / `evalscope_0102b.sh` / `study_waves_1_3.yaml`）；
  - `Modify`: `inferbench/adapters/engines/sglang_rules.py` 及对应单测 `tests/inferbench/test_study_domain.py`；
  - `Delete`: 无。
- **建议验收波次**：`Wave 1`（`B1`: `DSPARK b=3` vs `b=2`）、`Wave 2`（`B1`: `chunk=8192` vs `16384 + DISPATCH=4096` 及 `mem=0.85` vs `0.89`）、`Wave 3`（`B1 W4A8+THP` vs **`B3 1214-FP8+THP`** 精度与吞吐终极对决）。
- **关联资产与证据**：[0102 · 双模型对比总纲](./0102-deepseek-v4-and-v4.1-flash-bw1100-best-practice-plan-2027-01-02.md) · [1223 V4.1 历史部署清单](./1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md) · [DTK 26.10 升级方案 (`0101`)](./0101-hygon-bw1100-dtk2610-phased-upgrade-plan-2027-01-01.md) · `var/20261223.zip`（`config.json` / `model.safetensors.index.json` / `README.md`）· [Artificial Analysis: DeepSeek-V4.1-Flash (`40.0`)](https://artificialanalysis.ai/models/deepseek-v4-1-flash) · [HYGON-AI/inference-cookbook-das (PR `#808/#834`)](https://github.com/HYGON-AI/inference-cookbook-das)。
