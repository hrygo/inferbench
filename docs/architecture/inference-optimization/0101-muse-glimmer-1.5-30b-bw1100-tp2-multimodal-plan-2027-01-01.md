# 海光 BW1100 部署 Muse-Glimmer-1.5-30B（多模态 + DFlash-2）半机黄金架构与双臂 A/B 调优完整方案

**版本日期**：2027-01-01 ｜ **硬件底座**：海光 BW1100（144.0 GiB HBM3 / 卡，机内 `HSW` 8×8 1-hop 专用全互联） ｜ **目标模态**：全量多模态（文本 / 代码 / 图像 / 视频，常驻 1.8B ViT-G/14 视觉感知塔） ｜ **推理引擎**：SGLang（`sglang#59492` / `dev-muse-glimmer-15` + `sglang-router`）

## 执行摘要：核心架构裁决

在单卡 `144.0 GiB` HBM3、峰值 `354 TFLOPS`（BF16）、带宽 `2.4 TB/s`（算力/带宽平衡点 `147.5 FLOPs/Byte`）的海光 BW1100 集群上，部署原生 BF16 **Muse-Glimmer-1.5-30B + DFlash-2 投机草稿头（锁定多模态全量能力）** 的全局最优落地架构为：

1. **锁定最小标准算力积木——“半机黄金单元（1 颗 NUMA Socket · 4 张 BW1100 = `2 × TP=2`）”**：每个半机单元独占 1 颗 CPU Socket 及其直连的 4 张 BW1100（合计 `576.0 GiB` HBM3），内部拉起 **2 个独立 `TP=2` SGLang Worker** 与 **1 个 `sglang-router`（`cache_aware`）**。
2. **锁定 `TP=2` 为多模态与长上下文的唯一理论奇点**：主模型 `num_key_value_heads = 2` 决定了 `TP=2` 恰好实现每卡 1 个独立 KV Head（**零 KV 复制损耗**），单 `TP=2` 实例净可用 KV 池高达 **`181.3 GiB`**（单半机合计 **`362.6 GiB`**）；相比 `TP=1` 整机释放一半权重显存（净 KV 容量提升 **`+50.2%`**）、等并发吞吐提升 **`+27% ~ +46%`**、128K/256K 首字延迟与多模态编码等待砍半；而 `TP=4` 因触发 `2×` KV 物理复制导致有效容量暴跌 `41%` 且无单卡 KV 带宽收益，直接排除。
3. **锁定多模态专属显存护栏 `--mem-fraction-static 0.84`**：区别于纯文本模式，50 层 ViT-G/14 视觉塔在并发处理 4K 高分 UI 截图（单图最高 `4,096` 视觉 tokens）或长视频（最高 `600` 帧 = `76,800` 视觉 tokens）时会产生 `~3.5 GiB/卡` 的瞬态非静态激活峰值。将静态比例定在 `0.84` 可留出 **`23.04 GiB/卡`** 非静态空间（扣除运行时、Decode HIP Graph 与 ViT 峰值后仍保底 **`10.94 GiB/卡`** 净防 OOM 余量），确保绝不触发 DFlash-2 图捕获自动降级。
4. **双半机“实验即准生产”无缝演进**：调优阶段利用两块对称半机资源（半机 A `:30010` Control vs 半机 B `:30020` Challenger）执行 **4 波次同窗并行单变量（OFAT）A/B 擂台赛**；定版后零重装，直接将两块半机的 4 个 `TP=2` Worker 汇入顶层 `sglang-router`，平滑合流为 **`4 × TP=2`（`725.3 GiB` 净 KV 池、单机维护保留 `50%` 在线容量）** 的双活生产池。

## 一、 模型、视觉塔与 DFlash-2 精确几何基线

基于 [Meta 官方开发者文档](https://dev.meta.ai/docs/muse-glimmer/get-the-model)、[Hugging Face 官方仓库](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B) 与 [SGLang Muse Glimmer 1.5 部署手册](https://lmsysorg.mintlify.app/cookbook/autoregressive/Meta/MuseGlimmer1.5) 核验的底层张量几何参数如下（全部容量统一采用二进制真实显存口径 `1 GiB = 1024^3 Bytes`）：

| 组件模块 | 核心架构与 `config.json` 关键参数 | BF16 权重体积 | 单序列物理 KV 增长率与窗口封顶 |
| :--- | :--- | :--- | :--- |
| **主模型语言骨干** (`Muse-Glimmer-1.5-30B` LM) | `52` 层 (`hidden=6656`, `ffn=19968`), `32 Q / 2 KV` (GQA 16:1, `head_dim=128`), `vocab=202048` (非绑定), `max_pos=1048576` (1M) | `~52.1 GiB` (含词表头尾 `~27.8B` 参数) | **13 层全局注意力** (`layer_rope_theta=0` NoPE)：**`13 KiB / token`** 线性增长；**39 层滑动窗口** (`window=2048`, RoPE `500000`)：SGLang `SWAKVPool` 封顶 **`78 MiB / 序列`** |
| **多模态视觉感知塔** (`Perception Encoder` ViT-G/14) | `50` 层 (`hidden=1536`, `patch=14`, `temporal=2`, `spatial_merge=2`, 2D RoPE), `~1.8B` 参数，支持文本 + 图像 + 视频 | `~3.4 GiB` (主模型总计 `59.60 GB = 55.5 GiB`) | 视觉特征经融合投影后转化为等效序列 tokens 进入 LLM KV 池：**单图最高 `4,096` tokens**（1080p 截图约 `2,584` tokens）；**视频最高 `600` 帧**（`300` 帧对 × `256` = 封顶 **`76,800` tokens**） |
| **DFlash-2 投机草稿头** (`Muse-Glimmer-1.5-30B-assistant`) | `2.77B` 参数 (`DFlash2DraftModel`), `5` 层**全 `sliding_attention`** (`window=2048`, `is_causal=false`), `32 Q / 8 KV`, 跨层抽头 `[1,13,25,37,49]`, 双抽头动态卷积 (`2/16`) + 低秩路径选择器 (`256/top-16`), 训练 `block_size=16` | `5.54 GB = 5.1 GiB` (整实例合计 **`60.6 GiB`**) | 单层单 token 为 `4 KiB`（5 层共 `20 KiB / token`）；在 SGLang `#45700` 统一混合 SWA 池下严格按 2048 窗口回收，封顶 **`40 MiB / 序列`** |

**多模态 RadixCache 双重加速机理**：在 UI 走查、架构图解析与前端视觉编程等多轮 Agent 场景中，SGLang 将输入图像的哈希指纹纳入 RadixCache 前缀树。只要前端 `sglang-router` 将同一会话路由回原 `TP=2` 实例，第 2 轮起的追问与工具回调将**同时跳过 50 层 ViT 视觉编码计算与 13 层全局注意力 Prefill**，实现多模态多轮亚秒至秒级响应。

## 二、 拓扑定版理论依据：为什么锁定“半机 1 Socket · `2 × TP=2`”

结合集群 S0 硬件审计证据（海光节点单机 `8 × 144.0 = 1,152 GiB` HBM3，`hy_smi_topo.txt` 证实机内具备 **`HSW` 8×8 1-hop 专用全互联**，单机 RCCL 通信不绕行慢速 PCIe）与模型几何特征，锁定该拓扑的四项刚性依据如下：

1. **$TP = n_{kv} = 2$ 的全局最大 KV 容量奇点**：
   - `TP=1` 整机需驻留 8 份完整权重（吃掉 `484.8 GiB` = `42.1%` 显存），且将 KV 池切碎为 8 个仅 `~58 GiB` 的孤岛，多模态长会话极易触发 LRU 驱逐与跨实例负载均衡重算。
   - `TP=2` 每卡承载 `30.30 GiB` 权重与 1 个独立 KV Head（零复制），权重税降至 `21.0%`，单实例净 KV 池跃升至 **`181.3 GiB`**（单池即可驻留 **104 条** 128K 会话）。
   - `TP=4` 因 `TP > n_kv (2)` 迫使每对卡物理复制同一份 KV Head，单条 128K 序列物理显存从 `1.74 GiB` 翻倍至 `3.44 GiB`，整机有效并发容量较 `TP=2` 暴跌 **`-41%`**，且单卡 KV 访存带宽相比 `TP=2` 零下降（`2/4 = 1/2`），同时在非融合/量化路径受 [sglang#60031](https://github.com/sgl-project/sglang/issues/60165) 阻塞。
2. **等并发度（Iso-Concurrency）下的 Roofline 权重带宽摊销优势**：
   - 在固定总并发下，`TP=2` 每步仅从 HBM3 流式读取半份权重（`30.3 GiB/卡` vs `TP=1` 的 `60.6 GiB/卡`），而每步 `114` 次小包 AllReduce（`52×2` 主模型 + `5×2` 草稿头，载荷 `213~852 KB`）在 `HSW` 1-hop 专网上的同步耗时仅 **`1.2 ~ 3.4 ms`**，远小于省下的 `~18.3 ms` 权重读取耗时。因此在中低至中高并发全区间（单半机并发 `1 ~ 48` 路），`2 × TP=2` 的总吞吐较同卡数 `4 × TP=1` 高出 **`+27% ~ +46%`**，单流解码延迟与 128K Prefill TTFT 双双降低 **`42% ~ 44%`**。
3. **NUMA Socket 物理隔离对多模态 CPU 解码与 DFlash-2 步进的保护**：
   - 多模态请求中的高分 PNG/WebP 图像解码、图像分块缩放与 600 帧视频抽帧完全运行在**宿主机 CPU 与 DDR5 内存**上；同时 DFlash-2 单步仅 `~22 ms`，对 CPU Kernel 发射抖动高度敏感。
   - 以 **1 颗 CPU Socket（半机 4 卡 = `2 × TP=2`）** 为最小分配积木，配合 `numactl --cpunodebind --membind` 锁死本地 NUMA 域：既保证了 `Host → DCU` 视觉张量与长文 DMA 零跨 Socket 折返，又让同半机两个 `TP=2` 实例**共享同一份 `65.1 GB` Linux 内核 PageCache**，杜绝了碎片化混部引发的宿主机 `cgroup OOM` 与同核邻居 CPU 抢占。
4. **两条严禁触碰的算力池分布红线**：
   - **实例内红线**：同一个 `TP=2` 实例的 2 张卡必须在**同一物理机、同一 NUMA Socket 内的相邻直连卡对**（标准为 `(0,1)`、`(2,3)` 归 Socket 0，`(4,5)`、`(6,7)` 归 Socket 1；严禁跨机器组 `TP=2`，严禁拿跨 Socket 的 `(3,4)` 组 `TP=2`）。
   - **实例间弹性**：不同半机积木之间零张量通信，两块半机无论位于**同一台 8 卡专机的 Socket 0 与 Socket 1**，还是分处**两台不同服务器的空闲半机**，均可通过 `sglang-router` 无损合流（跨两台服务器还额外具备单机重启维护时 `50%` 容量零停机容灾能力）。

## 三、 多模态锁定版（`mem_fraction_static = 0.84`）显存预算与并发容量表

### 1. 单卡 → 单实例 → 单半机 → 双半机四级显存精确账本

纠正 SGLang `--mem-fraction-static`（仅管权重 + KV 池）与 vLLM `--gpu-memory-utilization` 的口径差异后，多模态生产定版账本如下：

| 显存科目 | 单张 BW1100 (`144.0 GiB`) | 单 `TP=2` 实例 (`288.0 GiB`) | 单半机实验单元 (`2×TP=2`, `576.0 GiB`) | 双半机合流生产池 (`4×TP=2`, `1,152.0 GiB`) |
| :--- | :--- | :--- | :--- | :--- |
| **静态分配池 (`0.84`)** | `120.96 GiB` | `241.92 GiB` | `483.84 GiB` | `967.68 GiB` |
| **其中：BF16 总权重（含 ViT + DFlash-2）** | `30.30 GiB` | `60.60 GiB` | `121.20 GiB` (`21.0%`) | `242.40 GiB` (`21.0%`) |
| **其中：净可用 KV Cache 池 (`SWAKVPool`)** | **`90.66 GiB`** | **`181.32 GiB`** | **`362.64 GiB`** | **`725.28 GiB`** |
| **非静态区 (`0.16`)：DTK + RCCL + `chunk=8192`** | `6.20 GiB` | `12.40 GiB` | `24.80 GiB` | `49.60 GiB` |
| **非静态区：Target + DFlash-2 Decode 图 (`bs≤16`)** | `2.40 GiB` | `4.80 GiB` | `9.60 GiB` | `19.20 GiB` |
| **非静态区：50 层 ViT 多图 / 600 帧视频瞬态峰值** | **`3.50 GiB`** | **`7.00 GiB`** | **`14.00 GiB`** | **`28.00 GiB`** |
| **非静态区：纯防 OOM 净安全余量** | **`10.94 GiB`** | **`21.88 GiB`** | **`43.76 GiB`** | **`87.52 GiB`** |

**启动控制台双池日志一眼验真标准（区分 CUDA 环形草稿池与海光 ROCm/Triton 实机口径，详见 §七.2 `sglang#58576`）**：
- **海光 BW1100 ROCm/Triton 实机正常态（`04_gate0_multimodal_verify.py` 自动识别为 `rocm_full_draft_kv_pool_sglang_58576`）**：因上游 `DFlashDraftKVRing` 当前仅在 CUDA `fa3/fa4/trtllm_mha` 下激活，海光 Triton 路径下 5 层草稿头会分配与主模型等长的独立 KV 池（单卡额外 `10 KiB/tok`），实机日志 `KV full / max_total_num_tokens` 落在 **`1,800,000 ~ 2,800,000 tokens/实例`** 区间（稳态推荐 `--context-length 131072`），且全程**不出现** `Disable DFLASH draft cuda graph`。
- **启用 `DFlashDraftKVRing` 后的双池理论满血态（`swa_ring_dual_pool`）**：`KV full` 落在 **`12,800,000 ~ 13,800,000 tokens`** 区间、`SWA` 落在 `220,000 ~ 320,000 tokens` 区间。
- **异常阻断态（立即停机排查）**：若出现 `Disable DFLASH` 图捕获回退，或可用总 token 数跌破 `1,400,000`，立即检查 `--mem-fraction-static` 与 `#59492` overlay 挂载优先级。

### 2. 多模态混合负载下的精确 KV 容量与推荐活跃并发护栏

将图像与视频帧折算为总等效上下文长度 $L_{\text{total}} = L_{\text{text}} + L_{\text{visual}}$ 后，不同典型多模态场景的容量边界如下：

| 典型业务场景与等效总长度 $L_{\text{total}}$ | 单序列物理 KV (`SWAKVPool`) | 单 `TP=2` 理论满载 | 单半机 (`2×TP=2`) `85%` 红线安全容量 | 单半机推荐活跃并发 (`max_running × 2`) |
| :--- | :--- | :--- | :--- | :--- |
| **常规 UI 截图 + 代码编辑**（2 张 1080p 图 `5.2K` + `26.8K` 文本 = **`32K`**） | `0.52 GiB` | `347 路` | **`589 路`**（双半机 `1,178 路`） | **`24 ~ 32 路`**（每实例 `12 ~ 16`） |
| **多图架构对比 + 仓库上下文**（4 张 4K 图 `16.4K` + `47.6K` 文本 = **`64K`**） | `0.93 GiB` | `195 路` | **`331 路`**（双半机 `662 路`） | **`20 ~ 32 路`**（每实例 `10 ~ 16`） |
| **长视频 / 超长多轮视觉 Agent**（600 帧视频 `76.8K` + `54.2K` 文本 = **`128K`**） | `1.74 GiB` | `104 路` | **`176 路`**（双半机 `352 路`） | **`16 ~ 24 路`**（每实例 `8 ~ 12`） |
| **极限全仓 + 多图长程重构**（多图 `16.4K` + `245.7K` 代码库 = **`256K`**） | `3.37 GiB` | `53 路` | **`90 路`**（双半机 `180 路`） | **`12 ~ 16 路`**（每实例 `6 ~ 8`） |

## 四、 完整可落地部署脚本、系统底座与五项生死护栏

### 1. 宿主机与 K8s 容器前置清单

1. **NUMA 拓扑核验**：上机先执行 `hy-smi --showtopo` 与 `numactl --hardware`，确认两块半机各自的 4 张卡位于同一 NUMA 域（例如 `NUMA 0`: 卡 `0,1,2,3`；`NUMA 1`: 卡 `4,5,6,7`）。
2. **宿主机内存与共享内存（防多模态解码 `cgroup OOM`）**：
   - 若以 **单 `TP=2` 实例为 1 个 K8s Pod**：配置 `resources.requests.memory: "96Gi"`、`limits.memory: "128Gi"`，挂载 `emptyDir { medium: Memory, sizeLimit: 32Gi }` 到 `/dev/shm`；同一宿主机上的两个 `TP=2` Pod 必须通过只读 `hostPath` 挂载同一宿主机模型目录以共享内核 PageCache。
   - 若以 **整块半机（`2 × TP=2` + `router`）为 1 个大 Pod / 裸金属 systemd 服务**：配置 `requests.memory: "144Gi"`、`limits.memory: "224Gi"`，`/dev/shm` `64Gi`。
3. **S0 PCIe/IOMMU 底座协同（对接集群 `maintenance-iommu-pt` 维护窗口）**：在已开启 `iommu=pt` 并关闭 49 桥 PCIe ACS 的节点（如首台演练机 `bw1100-bench-01`）上，多模态大图/长视频 `Host → DCU` DMA 拷入可进一步消除 IOMMU Device 1481 页表锁开销；未重启节点因机内已有 `HSW` 1-hop 专网，亦可直接先行部署压测。

### 2. 半机多模态黄金单元标准化启动脚本 (`start_half_node_multimodal.sh`)

该脚本同时支持**实验期双半机独立拉起**（分别暴露 `:30010` 与 `:30020`）与**转产期参数一键固化**：

```bash
#!/usr/bin/env bash
# 文件名: start_half_node_multimodal.sh
# 示例 1 — 拉起半机资源 A (Socket 0, 卡 0-3, 路由端口 30010):
#   HALF_TAG=A NUMA_NODE=0 GPU_PAIR_0=0,1 GPU_PAIR_1=2,3 BASE_PORT=8100 ROUTER_PORT=30010 ./start_half_node_multimodal.sh
# 示例 2 — 拉起半机资源 B (Socket 1 或另一节点 Socket, 卡 4-7, 路由端口 30020):
#   HALF_TAG=B NUMA_NODE=1 GPU_PAIR_0=4,5 GPU_PAIR_1=6,7 BASE_PORT=8200 ROUTER_PORT=30020 ./start_half_node_multimodal.sh
set -euo pipefail

HALF_TAG="${HALF_TAG:-A}"
MODEL_DIR="${MODEL_DIR:-<model-dir>/Muse-Glimmer-1.5-30B}"
DRAFT_DIR="${DRAFT_DIR:-<model-dir>/Muse-Glimmer-1.5-30B-assistant}"
LOG_DIR="${LOG_DIR:-./logs_half_${HALF_TAG}}"
mkdir -p "$LOG_DIR"

NUMA_NODE="${NUMA_NODE:-0}"
GPU_PAIR_0="${GPU_PAIR_0:-0,1}"
GPU_PAIR_1="${GPU_PAIR_1:-2,3}"
BASE_PORT="${BASE_PORT:-8100}"
ROUTER_PORT="${ROUTER_PORT:-30010}"

# 多模态生产推荐默认超参（AB 实验期通过环境变量按波次覆写）
DRAFT_TOKENS="${DRAFT_TOKENS:-8}"           # Wave 1 对比: 16 vs 8
CHUNK_SIZE="${CHUNK_SIZE:-8192}"            # Wave 2 对比: 8192 vs 4096
MAX_RUNNING="${MAX_RUNNING:-16}"            # Wave 3 对比: 16 vs 24
MEM_FRAC="${MEM_FRAC:-0.84}"                # Wave 3 对比: 0.84 vs 0.86 (多模态严禁 >0.86)
CACHE_THRESH="${CACHE_THRESH:-0.55}"        # Wave 4 对比: 0.55 vs 0.40
CONTEXT_LEN="${CONTEXT_LEN:-131072}"        # ROCm 全长草稿 KV 稳态默认 128K (超长文评测可覆写 262144)

# 海光 DTK 26.10 / RCCL / 离线防挂死与多模态缓冲环境变量（完整生产脚本见 specs/0101-muse-glimmer-15-bw1100-tp2/start_half_node_multimodal.sh）
[[ -f /etc/profile.d/vendor.sh ]] && source /etc/profile.d/vendor.sh
unset TRITON_HIP_CLANG_PATH USE_DCU_CUSTOM_ALLREDUCE DCU_VISIBLE_DEVICES http_proxy https_proxy HTTP_PROXY HTTPS_PROXY
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export TRITON_HIP_USE_ASYNC_COPY=0          # P0 (#60934): 防海光 BW DFlash-2 extend 异步拷贝挂死
export SGLANG_USE_AITER=0 SGLANG_ROCM_USE_AITER_MOE=0 SGLANG_VIT_MAX_PATCHES=16384
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_GRAPH_MIXING_SUPPORT=1 NCCL_IB_DISABLE=1

echo "[Half-${HALF_TAG}] Starting 2xTP=2 multimodal workers on NUMA=${NUMA_NODE} (${GPU_PAIR_0} & ${GPU_PAIR_1})..."
for idx in 0 1; do
  PAIR=$([ "$idx" -eq 0 ] && echo "$GPU_PAIR_0" || echo "$GPU_PAIR_1")
  PORT=$((BASE_PORT + idx))
  # 注意：多模态模式下严禁传 --language-model-only，确保完整加载 50 层 ViT-G/14 视觉塔
  HIP_VISIBLE_DEVICES="$PAIR" CUDA_VISIBLE_DEVICES="$PAIR" numactl --cpunodebind="$NUMA_NODE" --membind="$NUMA_NODE" \
    python3 -m sglang.launch_server \
      --model-path "$MODEL_DIR" \
      --served-model-name "Muse-Glimmer-1.5-30B" \
      --tp 2 \
      --speculative-algorithm DFLASH \
      --speculative-draft-model-path "$DRAFT_DIR" \
      --speculative-num-draft-tokens "$DRAFT_TOKENS" \
      --speculative-draft-attention-backend triton \
      --attention-backend triton \
      --mm-attention-backend triton_attn \
      --reasoning-parser muse \
      --tool-call-parser muse \
      --context-length "$CONTEXT_LEN" \
      --mem-fraction-static "$MEM_FRAC" \
      --kv-cache-dtype auto \
      --chunked-prefill-size "$CHUNK_SIZE" \
      --max-running-requests "$MAX_RUNNING" \
      --cuda-graph-max-bs "$MAX_RUNNING" \
      --disable-custom-all-reduce \
      --disable-prefill-cuda-graph \
      --enable-metrics \
      --host 0.0.0.0 \
      --port "$PORT" \
      > "${LOG_DIR}/sglang_w${idx}_${PORT}.log" 2>&1 &
done

for idx in 0 1; do
  PORT=$((BASE_PORT + idx))
  echo "[Half-${HALF_TAG}] Waiting for worker :${PORT}/health ..."
  for _ in $(seq 1 450); do
    if curl -fsS --noproxy '*' "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      break
    fi
    sleep 2
  done
  curl -fsS --noproxy '*' "http://127.0.0.1:${PORT}/health" >/dev/null
  grep -E "KV full|SWA|max_total_num_tokens|Disable DFLASH" "${LOG_DIR}/sglang_w${idx}_${PORT}.log" | tail -n 5 || true
done

echo "[Half-${HALF_TAG}] Starting offline-hardened cache-aware sglang-router on :${ROUTER_PORT}..."
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 numactl --cpunodebind="$NUMA_NODE" --membind="$NUMA_NODE" \
  python3 -m sglang_router.launch_router \
    --policy cache_aware \
    --model-path "$MODEL_DIR" \
    --tokenizer-path "$MODEL_DIR" \
    --cache-threshold "$CACHE_THRESH" \
    --balance-abs-threshold 3 \
    --balance-rel-threshold 1.5 \
    --host 0.0.0.0 \
    --port "$ROUTER_PORT" \
    --worker-urls "http://127.0.0.1:${BASE_PORT}" "http://127.0.0.1:$((BASE_PORT + 1))" \
    > "${LOG_DIR}/router_${ROUTER_PORT}.log" 2>&1 &

sleep 2
curl -fsS --noproxy '*' "http://127.0.0.1:${ROUTER_PORT}/v1/models" | head -c 400
echo ""
echo "[Half-${HALF_TAG}] READY on http://127.0.0.1:${ROUTER_PORT}"
```

### 3. 实验结束后一键合流为双半机 `4 × TP=2` 生产池

A/B 调优锁定最优参数组合后，将半机 A 与半机 B 按同一冠军参数拉起，仅需替换顶层生产网关 `sglang-router` 挂载全部 4 个 Worker URL（无需停机重导权重）：

```bash
HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 python3 -m sglang_router.launch_router \
  --policy cache_aware \
  --model-path "$MODEL_DIR" \
  --tokenizer-path "$MODEL_DIR" \
  --cache-threshold <WINNER_CACHE_THRESH> \
  --balance-abs-threshold 3 \
  --balance-rel-threshold 1.5 \
  --host 0.0.0.0 \
  --port 30000 \
  --worker-urls \
    "http://<half-a-host>:8100" "http://<half-a-host>:8101" \
    "http://<half-b-host>:8200" "http://<half-b-host>:8201"
```

### 4. 五项引擎与客户端契约生死护栏

1. **严禁开启 `fp8_e4m3` 或 `nvfp4` KV 量化**：[SGLang 官方后端说明](https://sgl-project.github.io/advanced_features/attention_backend.html)确认 ROCm `aiter` 在混合 SWA 模型上开启 `fp8_e4m3` 会在批解码时返回静默错误输出，`SWAKVPool` 开启 `nvfp4` 直接崩溃；全程锁定 `--kv-cache-dtype auto`（原生 BF16）。
2. **必加 `--disable-prefill-cuda-graph` 与 `--disable-custom-all-reduce`**：分别规避 [sglang#35437](https://github.com/sgl-project/sglang/issues/35437) DFLASH 下 Breakable CUDA Graph 启动断言/首请求越界，以及 [sglang#60165](https://github.com/sgl-project/sglang/issues/60165) 非 Hopper 架构 `TP=2` 验证图捕获死锁。若首请求仍出现 100% 算力挂死（[sglang#29347](https://github.com/sgl-project/sglang/issues/29347) HIP 投机采样回退缺陷），临时加 `--disable-cuda-graph` 二分定位。
3. **解析器与停止符硬契约**：SGLang 必须传 `--reasoning-parser muse --tool-call-parser muse`（将思维链分流至 `reasoning_content`、工具调用分流至 `tool_calls`）；客户端与网关 `stop` 仅允许 token ID `200001` 与 `200008`，**严禁将 `<|eom|>` 写入 `stop`**，否则多模态分析完思考块或发出工具调用后会提前截断正文。
4. **按业务场景分级传递 `reasoning_effort` 与采样温度**：模型默认总是开启推理且默认强度为 `xhigh`（映射值 `512`，单任务平均输出高达 `66.2K` tokens）、默认采样为 `temperature=1.0, top_p=0.95, top_k=64`。生产接入小原 Work 时建议按场景分流：
   - **UI 截图结构提取 / JSON 工具调用 / 代码补全**：请求体传 `temperature: 0.0 ~ 0.2`、`reasoning_effort: "medium"`（`32`）或 `"high"`（`256`），既避免思维链耗尽 `max_tokens` 造成空正文，又能将 DFlash-2 平均接受长度从 `~2.1` 拉升至 `~3.8+ tok/步`；
   - **复杂架构视觉推理 / 跨文件重构**：传 `reasoning_effort: "xhigh"`（`512`）并确保 `max_tokens ≥ 8192`。
5. **多模态大图与长视频网关限流保护**：在反向代理（`nginx`）放开 `client_max_body_size 128m;` 以支持多图 Base64 与视频帧请求；单请求建议通过网关策略限制单轮最多 `8` 张高分图或 `≤ 600` 帧视频，防止恶意超大媒体包冲高宿主机内存。

## 五、 理论性能预期目标与生产验收记分卡（SLO Targets）

### 1. 单半机（`2 × TP=2` · 4 卡）并发阶梯理论预测表（64K / 128K + 多模态编码）

| 负载类型与上下文 | `C_half = 1` (单流体感) | `C_half = 8` (每实例 `B=4`) | `C_half = 16` (每实例 `B=8`) | `C_half = 24` (每实例 `B=12`) | `C_half = 32` (满槽 `B=16`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **代码 / JSON 工具调用 (`64K`, `block=8`, `α≈3.4`)** | `161 tok/s` (`6.2 ms`) | `1,116 tok/s` (`7.2 ms`) | `1,892 tok/s` (`8.5 ms`) | `2,450 tok/s` (`9.8 ms`) | **`2,845 tok/s` (`11.2 ms`)** |
| **代码 / JSON 工具调用 (`64K`, `block=16`, `α≈3.8`)** | **`173 tok/s` (`5.8 ms`)** | **`1,119 tok/s` (`7.2 ms`)** | `1,683 tok/s` (`9.5 ms`) | `1,806 tok/s` (`13.3 ms`) | `1,861 tok/s` (`17.2 ms`) |
| **UI 多图 + 代码 Agent (`128K`, `block=8`, `α≈3.4`)** | `158 tok/s` (`6.3 ms`) | `1,057 tok/s` (`7.6 ms`) | `1,724 tok/s` (`9.3 ms`) | `2,172 tok/s` (`11.1 ms`) | **`2,466 tok/s` (`13.0 ms`)** |
| **开放视觉推理 (`128K`, `temp=1.0`, `block=8`, `α≈2.0`)** | `94 tok/s` (`10.6 ms`) | `629 tok/s` (`12.7 ms`) | `1,027 tok/s` (`15.6 ms`) | `1,293 tok/s` (`18.6 ms`) | **`1,469 tok/s` (`21.8 ms`)** |
| **对照：关闭 DFlash-2 纯 BF16 (`128K`)** | `55 tok/s` (`18.1 ms`) | `401 tok/s` (`19.9 ms`) | `715 tok/s` (`22.4 ms`) | `968 tok/s` (`24.8 ms`) | `1,176 tok/s` (`27.2 ms`) |

### 2. 多模态视觉编码与长上下文冷/热首字延迟（TTFT）目标表

| 请求输入形态（单 `TP=2` 实例） | ViT-G/14 视觉编码耗时 | 首轮 100% 冷启动总 TTFT | 多轮 80% RadixCache 热命中 TTFT | 生产 P1 验收绿线 (`TTFT p95`) |
| :--- | :--- | :--- | :--- | :--- |
| **单张 1080p UI 截图 + `4K` 提示词**（共 `~6.6K` tok） | `~0.11 ~ 0.18 s` | `1.15 ~ 1.45 s` | **`0.35 ~ 0.55 s`**（跳过 ViT 重编码） | 冷 `≤ 2.5 s` / 热 `≤ 1.0 s` |
| **4 张 4K 架构/UI 图 + `16K` 代码**（共 `~32.4K` tok） | `~0.75 ~ 1.35 s` | `6.30 ~ 7.10 s` | **`1.55 ~ 2.10 s`**（`~3.6x` 提速） | 冷 `≤ 10.0 s` / 热 `≤ 3.5 s` |
| **多图多轮视觉编程（共 `64K` tok）** | `~0.40 ~ 0.75 s` | `11.6 ~ 12.4 s` | **`2.85 ~ 3.40 s`**（`~4.0x` 提速） | 冷 `≤ 16.0 s` / 热 `≤ 5.0 s` |
| **600 帧长视频 (`76.8K` 视觉 tok) + `51K` 上下文 (`128K`)** | `~2.80 ~ 4.80 s` | `25.2 ~ 28.5 s` | **`6.10 ~ 7.20 s`**（多轮追问视频细节） | 冷 `≤ 38.0 s` / 热 `≤ 10.0 s` |
| **超长全仓 + UI 设计稿 (`256K` tok)** | `~0.40 ~ 0.75 s` | `58.6 ~ 62.0 s` | **`14.8 ~ 16.5 s`**（`~4.0x` 提速） | 冷 `≤ 75.0 s` / `ttft_gt_120s == 0` |

### 3. 合流后双半机（`4 × TP=2` · 8 卡）整池总交付能力目标

- **整池峰值有效吞吐（代码 / 结构化工具调用）**：**`4,900 ~ 5,690 tok/s`**（折合单卡有效吞吐 **`610 ~ 710 tok/s/card`**，为常规无投机 BF16 的 `2.1x` 以上）。
- **整池峰值有效吞吐（`temp=1.0` 默认 `xhigh` 开放多模态推理）**：**`2,580 ~ 2,940 tok/s`**（折合单卡 **`320 ~ 368 tok/s/card`**）。
- **P0 安全与防降智硬底线**：`error_count == 0`、`retracted_delta == 0`（零 KV 抢占回退）、`hbm_peak_pct ≤ 92.0%`、`ram_peak_pct ≤ 85.0%`、`empty_content_count == 0`、`tag_leak_count == 0`、`tool_call_structured_gate` `8/8 HTTP 200`、多模态图像/视频理解与 `builtin_intelligence_500` 题库判定 `PASS`。

## 六、 双半机同窗并行 4 波次 OFAT + Wave 5 交叉互换 A/B 实验方案（对接 `InferBench Study`）

依托 **半机资源 A（`:30010`）** 与 **半机资源 B（`:30020`）** 两块物理隔离的对称算力单元，采用 `InferBench` 原生支持的 `hardware_alignment: matched_node_parallel` + `topology_mode: two_arm_ab` 执行 **“Gate-0 对齐 + 4 波次单变量（OFAT）同窗擂台赛 + 交叉互换 Finals”**。

### 1. Gate-0 前置同参基线校验（必做，约 25 分钟）

在启动第一波异参 A/B 之前，先让半机 A 与半机 B 以**完全一致的初始参数**（`DRAFT_TOKENS=8, CHUNK_SIZE=8192, MAX_RUNNING=16, MEM_FRAC=0.84, CACHE_THRESH=0.55`）拉起，依次执行以下三项硬校验：

1. **多模态冒烟与视觉缓存命中核验**（向 `:30010` 与 `:30020` 各连续发 2 轮带同一张高分 UI 截图的请求，验证 `HTTP 200`、`reasoning_content` 正常剥离，且第 2 轮 TTFT 缩短 `3x` 以上）：
   ```bash
   python3 - << 'PY'
   import base64, io, json, time, urllib.request
   from PIL import Image, ImageDraw

   # 生成一张 1920x1080 标准高分测试 UI 图（无外部文件依赖）
   img = Image.new("RGB", (1920, 1080), (245, 247, 250))
   d = ImageDraw.Draw(img)
   d.rectangle([120, 120, 1800, 960], outline=(37, 117, 252), width=6)
   d.text((180, 200), "InferBench Multimodal Gate-0 Probe: Port 30010 / 30020", fill=(15, 23, 42))
   buf = io.BytesIO()
   img.save(buf, format="PNG")
   b64 = base64.b64encode(buf.getvalue()).decode("ascii")

   for port in (30010, 30020):
       for turn in (1, 2):
           payload = {
               "model": "Muse-Glimmer-1.5-30B",
               "temperature": 0.0,
               "max_tokens": 512,
               "reasoning_effort": "medium",
               "messages": [{
                   "role": "user",
                   "content": [
                       {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                       {"type": "text", "text": f"请识别图中框线颜色与文字内容（第 {turn} 轮校验），并以紧凑 JSON 返回。"}
                   ]
               }]
           }
           t0 = time.monotonic()
           req = urllib.request.Request(
               f"http://127.0.0.1:{port}/v1/chat/completions",
               data=json.dumps(payload).encode("utf-8"),
               headers={"Content-Type": "application/json"},
           )
           with urllib.request.urlopen(req, timeout=120) as resp:
               body = json.loads(resp.read().decode("utf-8"))
           dt = time.monotonic() - t0
           msg = body["choices"][0]["message"]
           assert msg.get("content"), f"Port {port} turn {turn} returned empty content!"
           print(f"Port :{port} Turn {turn} OK | elapsed={dt:.2f}s | usage={body.get('usage')}")
   PY
   ```
2. **双半机同参性能底噪校验**：对两块半机同窗运行 `tool_call_structured_gate` + `baseline_smoke`，确认双半机在同参下的吞吐与 TTFT 差异 **小于或等于 `3.0%`**（若两块半机分处不同物理机且其中一台未开 `iommu=pt`，记录初始偏差并在第 4 波用交叉互换消除）。
3. **防降智 500 题准入基线**：在 Control 半机跑通一次 `intel_5d_eval`（`builtin_intelligence_500`，注意请求体使用 `reasoning_effort: "high"`，禁用旧 oMLX 脚本的私有字段 `thinking_budget`），锁定无损精度锚点。

### 2. 四波次双半机并行 A/B 调优矩阵

每一波严格只改变 **1 个正交变量**，每波跑 `replicates: 3`（自动计算 Bootstrap 95% 置信区间）并启用 `cache_cleanup_enabled: true` + `prompt_length_calibration: auto` + `steady_state_window_mode: trim_pct (0.15)`：

| 波次 | 半机 A (`:30010` Control) | 半机 B (`:30020` Challenger) | 核心评测负载（`InferBench` 原子 + 多模态探针） | 胜出晋级判据（P0 全绿前提下） |
| :--- | :--- | :--- | :--- | :--- |
| **Wave 1** 投机验证块寻优 | `DRAFT_TOKENS=16` (`chunk=8192, mrr=16, mem=0.84, router=0.55`) | **`DRAFT_TOKENS=8`** (其余完全一致) | `tool_call_structured_gate`, `spec_decode_code_edit`, `goodput_concurrency_sweep`, `reasoning_cot_asymmetric` + 4K 多图并发压测 (`C=2..32`) | 验证 `C_half ≥ 10` 时 `block=8` 是否显著拉高 `goodput_tok_s_per_gpu` (`+25%~50%`) 且压低 `s2b_tpot_p95_ms`；若低并发单流场景占比极高且 `C_half` 常年 `≤ 8` 则留 `16`，否则 `8` 晋级为新擂主 |
| **Wave 2** 多模态长文混批防抖 | Wave 1 胜者 + `CHUNK_SIZE=8192` | Wave 1 胜者 + **`CHUNK_SIZE=4096`** | `prefill_decode_interference`, `context_length_ladder`, `prefix_cold_warm_pair` + 后台解码混入 4 图/视频请求 | 混批解码 `s2b_tpot_p95_ms` 改善超 `20%`（预期抖动峰值从 `~1.8s` 降至 `~0.9s`），且 128K 冷 `ttft_p95` 退化不超过 `10%` 则 `4096` 晋级 |
| **Wave 3** 多模态水位与并发槽位 | Wave 2 胜者 + `MAX_RUNNING=16, MEM_FRAC=0.84` | Wave 2 胜者 + **`MAX_RUNNING=24, MEM_FRAC=0.86`** | `slo_knee_point_finder`, `kv_cache_eviction_thrash`, `heavy_tail_trace_replay` + 并发 4×4K 大图峰值冲击 | 在并发大图冲击下严格满足 `hbm_peak_pct ≤ 92.0%`、零 OOM、零 `Disable DFLASH graph`、`retracted_delta == 0` 且 SLO 拐点 Goodput 更高者晋级（若 `0.86` 触碰 92% 水位则退守 `0.84`） |
| **Wave 4** 双池路由阈值与互换封板 | Wave 3 胜者 + `CACHE_THRESH=0.55` | Wave 3 胜者 + **`CACHE_THRESH=0.40`** | `router_session_affinity_kv`, `coding_multiturn_session` (`snowball`), `soak_endurance_stability` + 多轮图文追问 | 取多轮热缓存命中率（`≥ 85%`）与雪球会话综合 TTFT p95 更优者；随后将 **最终冠军 vs Wave 1 初始基线在半机 A/B 互换机器复测 1 轮**（偏差 `≤ 5%`）并完成 30 分钟 S4 浸泡后封板 |

### 3. `InferBench` 静态校验适配说明与四波次规范 Study YAML

**`InferBench` `sglang_rules.py` 原生 `DFLASH` 批大小槽位规则（已合入主干）**：
上游 SGLang `#59492` 的 `--cuda-graph-max-bs` 参数单位是**并发请求批大小**（传 `16` 即捕获 `16` 路请求 × `8/16` 验证词元图，而非 `DSPARK` 展平词元槽位；若误传 `256` 会直接撑爆显存 OOM）。当前仓库主干 `inferbench/adapters/engines/sglang_rules.py` 已内置 `REQUEST_BATCH_GRAPH_SPEC_ALGOS = frozenset({"DFLASH"})` 与 `speculative_num_draft_tokens -> speculative_block_size` 自动折算，无论静态校验还是 `live_reprobe` 自动采回 `/get_server_info` 均原生零误报通过。

#### Wave 1 规范 Study 定义 (`wave1_block16_vs_8.yaml`)

```yaml
name: "muse-glimmer-15-mm-halfnode-tp2-w1-block16-vs-8"
description: "多模态锁定 (+ViT, mem=0.84) 双半机 2×TP=2 同窗并行对比 DFlash-2 验证块 16 vs 8"
topology_mode: two_arm_ab
default_switch_mode: manual_gate
hardware_alignment: matched_node_parallel
common_invariants:
  model: "Muse-Glimmer-1.5-30B"
  temperature: 0.0
  cache_cleanup_enabled: true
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
  - name: "wave1-mm-dflash-block"
    track_kind: "exploration"
    waves:
      - wave_no: 1
        name: "Wave 1: Multimodal DFlash-2 Block 16 vs Block 8"
        arms:
          - label: "W1-A0-blk16"
            role: "control"
            service_id: "<service-id-half-a>"
            engine: "sglang"
            cli_params:
              tp_size: 2
              speculative_algorithm: "DFLASH"
              speculative_block_size: 15
              chunked_prefill_size: 8192
              max_running_requests: 16
              kv_cache_dtype: "auto"
            purpose: "多模态 (+ViT, mem=0.84) 官方默认 16-token 验证块基线"
          - label: "W1-B1-blk8"
            role: "challenger"
            parent_label: "W1-A0-blk16"
            service_id: "<service-id-half-b>"
            engine: "sglang"
            cli_params:
              tp_size: 2
              speculative_algorithm: "DFLASH"
              speculative_block_size: 7
              chunked_prefill_size: 8192
              max_running_requests: 16
              kv_cache_dtype: "auto"
            purpose: "多模态 (+ViT, mem=0.84) 适配 BW1100 算力拐点的 8-token 验证块"
```

#### Wave 2 ~ Wave 4 关键 `arms` 与 `atoms` 演进模板

- **Wave 2（`wave2_chunk8192_vs_4096.yaml`）**：
  - `suite_spec.atoms`：`["prefill_decode_interference", "context_length_ladder", "prefix_cold_warm_pair", "coding_multiturn_session"]`
  - `W2-A0-chunk8k`（`service_id: <service-id-half-a>`）：继承 Wave 1 胜出 `speculative_block_size`（如 `7`），`chunked_prefill_size: 8192`
  - `W2-B1-chunk4k`（`service_id: <service-id-half-b>`）：`chunked_prefill_size: 4096`
- **Wave 3（`wave3_mrr16_vs_24.yaml`）**：
  - `suite_spec.atoms`：`["slo_knee_point_finder", "goodput_concurrency_sweep", "kv_cache_eviction_thrash", "heavy_tail_trace_replay"]`
  - `guardrail_policy.expected_retractions`：`null`（允许 `kv_cache_eviction_thrash` 单独记录淘汰而不误判 P0 失败，其余原子仍执行零回退）
  - `W3-A0-mrr16`（`<service-id-half-a>`，进程 `MEM_FRAC=0.84`）：`max_running_requests: 16`
  - `W3-B1-mrr24`（`<service-id-half-b>`，进程 `MEM_FRAC=0.86`）：`max_running_requests: 24`
- **Wave 4（`wave4_router055_vs_040.yaml`）**：
  - `suite_spec.atoms`：`["router_session_affinity_kv", "coding_multiturn_session", "rag_shared_knowledge_qa", "soak_endurance_stability"]`
  - `W4-A0-r055`（`<service-id-half-a>`，Router `--cache-threshold 0.55`） vs `W4-B1-r040`（`<service-id-half-b>`，Router `--cache-threshold 0.40`），在 `effective_server_info` 中标注 `router_cache_threshold: 0.55` vs `0.40` 以区分同参 Worker 服务签名。

### 4. `InferBench` 标准操作闭环命令（HTTP API / CLI 双轨）

```bash
# 1) 刷新拓扑并确认半机 A (:30010) 与半机 B (:30020) 已注册生成对应 service_id
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/services/sync"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/services"

# 2) 创建 DRAFT 草稿并执行静态规则校验（绝不自动触发发压）
inferbench study create -f wave1_block16_vs_8.yaml --validate

# 3) 对双臂分别执行只读 Gate-0 Preflight Dry-Run
inferbench study preflight --study <STUDY_ID> --arm W1-A0-blk16 --dry-run
inferbench study preflight --study <STUDY_ID> --arm W1-B1-blk8 --dry-run

# 4) 人工复核阶段矩阵与预估耗时后，确认启动调度并走现场指纹重探放行
inferbench study confirm --study <STUDY_ID>
inferbench study resume --study <STUDY_ID> --manual-confirm

# 5) 导出带 Bootstrap 95% CI 与 Pareto 前沿的 HTML 记分卡及离线镜像归档
inferbench study scorecard --study <STUDY_ID> --format html --out wave1_scorecard.html
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  -d '{"mode":"studies","study_ids":["<STUDY_ID>"]}' \
  "$INFERBENCH_CONTROL_URL/v1/mirrors/export"
```

## 七、 全链路落地障碍审计、双 DTK（26.10 / 26.04.1）自适应加固与应急预案

基于对 `sglang#59492`（commit `a26effc9`）源码、海光 BW1100 现网容器基线、上游 ROCm / DFlash-2 / Router 缺陷库及 `InferBench` 控制面租约机制的交叉审计，工程包已在进入内网前完成以下全链路加固闭环：

### 1. 源码级 P0 / Wave64 必选热补丁（`patches/apply_sglang_pr59492_bw1100_fixes.py` + `sglang_pr59492_bw1100_p0_fixes.patch.txt`）

| 补丁项 | 源码位置与触发机理 | 固化修复逻辑 |
| :--- | :--- | :--- |
| **`RMSNorm(has_weight=False)` CPU Tensor 漏注册**（`sglang#59547`） | `muse_glimmer.py:255,388,1083` 的 QK-Norm 与多模态 `perception_emb_norm` 启用 `has_weight=False`，而 `srt/layers/layernorm.py:478` 直接赋值普通属性 `self.weight = torch.ones(...)`，导致 `.cuda()` 后权重滞留 CPU `float32`，首次前向触发 `cuda:0 and cpu` 设备冲突崩溃 | 改为 `self.register_buffer("weight", torch.ones(hidden_size, dtype=weight_dtype), persistent=False)`，随模型自动迁移至 HBM3 与目标精度 |
| **海光 Wave64 结构化输出线程块越界** | `kernels/ops/grammar/bitmask_ops.py:139` 按 NVIDIA Warp=32 计算 `num_warps = 4096 // 32 // 4 = 32`；在海光 BW1100（**Wave64，`warp_size = 64`**）上申请 `32 × 64 = 2048` 线程，突破硬件 `1024` 线程/Block 上限导致 XGrammar `tool_call_structured_gate` 报 `OutOfResources` | 检测到 `torch.version.hip` 时按 `64` 折算并强制封顶 `num_warps <= 16`（`<= 1024` 线程）；同步加固 `kernels/ops/attention/metadata.py:655` |
| **非流式前缀误截断**（`sglang#57232`）与 **Py3.10 `tomllib` 回退** | `muse_glimmer_format.py:48` 在校验 `recipient` 不含空白前提前判定 `<|message|>`，导致 `stream=False` 下 `to=...` 普通文本被误吞；Python 3.10 标准库无 `tomllib` | 调整 `could_start_header()` 先校验 `recipient` 无空白；在混合缓存加载器中增加 `except ImportError: import tomli as tomllib` |

### 2. 运行时防挂死、离线路由与 ROCm 全长 Draft KV 显存重核

- **海光 BW + `DFlash-2` 死锁与后端覆盖防护**：强制导出 `TRITON_HIP_USE_ASYNC_COPY=0`（规避 `sglang#60934` 海光 BW 在 `DFlash-2` extend 阶段的异步拷贝挂死），显式指定 `--attention-backend triton --mm-attention-backend triton_attn --speculative-draft-attention-backend triton`（锁定 4K 多图线性显存 `VisionTritonAttention`，并防止非 SM100 卡回退覆盖至 `flashinfer` 引发 `sglang#60165` 图捕获挂死），同时导出 `SGLANG_USE_AITER=0`（防止 ROCm `aiter` 在长上下文下对 `mem_fraction_static` 施加 `0.85×` 隐式扣减）。
- **断网环境 `sglang-router 0.3.2` 120s `/health` 假死根治**（`sglang#29764`）：`v0.3.2` 网关后台无条件触发 `submit_tokenizer_job`，若未显式绑定本地路径会在内网断网环境下陷入约 120 秒外网重试并占满 Tokio 工作线程。半机与合池 Router 均已强制传入 `--model-path "$MODEL_DIR" --tokenizer-path "$MODEL_DIR"` 并导出 `HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1`。
- **ROCm 下 Draft KV 全长分配显存重核**（`sglang#58576`）：`DFlashDraftKVRing` 仅在 `is_cuda=True` 且 `trtllm_mha/fa3/fa4` 下生效；在海光 ROCm/Triton 路径下，5 层 Draft 头会分配与主模型等长 `max_total_num_tokens` 的独立 KV 池（`TP=2` 下单卡额外 `10 KiB/tok`）。在单卡 `144.0 GiB`、`--mem-fraction-static 0.84` 下，扣除主模型+ViT（`27.73 GiB/卡`）与 Draft（`2.58 GiB/卡`）后净 KV 池仍达 **`90.65 GiB/卡`（单实例 `181.30 GiB`）**，实得容量仍高达 **`1.8M ~ 2.8M` tokens/实例**；将稳态默认 `--context-length` 收敛至 **`131072`（128K）** 并设置 `SGLANG_VIT_MAX_PATCHES=16384`、`PYTORCH_HIP_ALLOC_CONF=expandable_segments:True`，即可为 ViT 未命中激活峰值（`#55738`）与 DFlash 首次请求懒加载 Triton 内核（`#60165`）保留完整的 `23.04 GiB/卡` 动态安全区。
- **容器设备可见性、`numactl` 自降级与控制面防锁冲突**：同时注入 `HIP_VISIBLE_DEVICES` 与 `CUDA_VISIBLE_DEVICES`；启动前探测 `numactl --membind` 权限，在无 `CAP_SYS_NICE` 的容器内自动降级至 `--cpunodebind`；`06_run_ab_study.py` 在单台 8 卡机注册双半机时自动拆分为 `<node>-numa0` 与 `<node>-numa1` 两个逻辑节点，规避 `InferBench` `matched_node_parallel` 模式下 `acquire_leases_atomic` 的同 `node_id` 租约互斥冲突。

### 3. `DTK 26.10` 首选底座与 `DTK 26.04.1` 兼容底座双栈准入红线

- **首选底座 `DTK 26.10`（宿主机内核驱动 `>= rock-6.4.2-V2.1.0`）**：推荐使用 `sglang0.5.22-ubuntu22.04-dtk2610-py3.12-sf_b075`（`Python 3.12 + Torch 2.11 + LLVM 22 COV6 + Triton 3.6/3.7`），原生满足 `PR #59492` 的 `Python >= 3.11` 要求。容器启动必须遵守四条红线：① **只挂载 `/opt/hyhal`，严禁将宿主机 `/opt/dtk` 挂入容器**且必须 `unset TRITON_HIP_CLANG_PATH`；② 同时透传 `--device=/dev/kfd --device=/dev/mkfd --device=/dev/dri`（缺 `/dev/mkfd` 会导致 `hy-smi` 无法采集功耗/利用率）并配 `--ipc=host`（或 K8s `64Gi` Memory `emptyDir` + `224Gi` Pod 内存上限）；③ 统一使用 `bash -lc` 启动以加载 `/etc/profile.d/vendor.sh` 动态库路径；④ 严守 `--no-deps` 按需补齐缺失辅助 wheel，保持 `numpy 1.26.x`（低于 `2.0`）C ABI 不被篡改。
- **向下兼容底座 `DTK 26.04.1`（宿主机内核驱动 `rock-6.3.30+`）**：在暂未升级宿主机驱动的存量节点上，套件通过 `--ignore-requires-python`、`00_sglang_pr59492_overlay.pth` 路径抢占及离线预置的 `cp310` / `tomli` wheel 无缝兼容现网 `0.5.18-dtk26041` / `0.5.23-dtk26041` 镜像。

## 八、 参考资料与上游证据索引

1. Meta Superintelligence Labs — [Muse Glimmer 1.5 官方模型与规格文档](https://dev.meta.ai/docs/muse-glimmer/get-the-model) · [DFlash-2 投机解码技术说明](https://dev.meta.ai/docs/muse-glimmer/spec-decode) · [采样与思考强度配置](https://dev.meta.ai/docs/muse-glimmer/settings)
2. Hugging Face 官方权重与配置 — [meta-models/Muse-Glimmer-1.5-30B](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B) · [meta-models/Muse-Glimmer-1.5-30B-assistant](https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-assistant)
3. SGLang 官方与社区工程证据 — [SGLang Muse Glimmer 1.5 部署手册 (`sglang#59492`)](https://lmsysorg.mintlify.app/cookbook/autoregressive/Meta/MuseGlimmer1.5) · [SGLang Attention Backend ROCm `aiter` SWA BF16 规范](https://sgl-project.github.io/advanced_features/attention_backend.html) · [TP2 + DFLASH 图捕获与 `SWAKVPool` 实测日志 (`sglang#60165`)](https://github.com/sgl-project/sglang/issues/60165) · [DFLASH Prefill BCG 断言修复 (`sglang#35437`)](https://github.com/sgl-project/sglang/issues/35437) · [ROCm/HIP 投机采样死锁排查 (`sglang#29347`)](https://github.com/sgl-project/sglang/issues/29347)
4. vLLM 与第三方独立压测基准 — [vLLM Muse Glimmer 1.5 技术博客](https://vllm-project.github.io/2026/12/21/muse-glimmer-1-5.html) · [vLLM DFlash-2 禁用 SWA 块回收缺陷 (`vllm#75894`)](https://github.com/vllm-project/vllm/issues/75894) · [Spheron Research: SGLang BF16 DFlash-2 并发加速比实测](https://www.spheron.network/research/muse-glimmer-15-nvfp4-dflash2-kv/)
5. 海光 BW1100 硬件与生态基线 — [Hygon BW1100 144GB HBM3 硬件规格](https://gpus.runwhere.cn/accelerators/hygon-bw1100?lang=en) · [HYGON-AI DCU 推理手册 (`NCCL_GRAPH_MIXING_SUPPORT=1`)](https://github.com/HYGON-AI/inference-cookbook-das) · 本地 `InferBench` 集群 S0 硬件拓扑审计归档（`hy_smi_topo.txt` `HSW` 8×8 1-hop 矩阵与 `inferbench-study` 多臂实验规范）
6. 上游缺陷与加固核验索引 — [Muse-Glimmer `RMSNorm(has_weight=False)` CPU Tensor 修复 (`sglang#59547`)](https://github.com/sgl-project/sglang/issues/59547) · [海光 BW `DFlash-2` Extend 挂死与 `TRITON_HIP_USE_ASYNC_COPY=0` (`sglang#60934`)](https://github.com/sgl-project/sglang/issues/60934) · [`sglang-router v0.3.2` 离线 Tokenizer 阻塞排查 (`sglang#29764`)](https://github.com/sgl-project/sglang/issues/29764) · [非 CUDA 平台 `DFlashDraftKVRing` 全长 KV 分配说明 (`sglang#58576`)](https://github.com/sgl-project/sglang/issues/58576) · [多图未命中 ViT 批编码上限 `SGLANG_VIT_MAX_PATCHES` (`sglang#55738`)](https://github.com/sgl-project/sglang/issues/55738) · [`MuseGlimmerDetector` 非流式前缀解析边界 (`sglang#57232`)](https://github.com/sgl-project/sglang/issues/57232)
