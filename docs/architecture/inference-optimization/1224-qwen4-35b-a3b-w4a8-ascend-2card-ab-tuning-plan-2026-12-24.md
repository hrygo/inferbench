# Qwen4-35B-A3B（W4A8）昇腾 2×910B3 部署初始化基线与 A/B 调优方案

> **版本**：`v1.1-draft` ｜ **日期**：2026-12-24 ｜ **对应 Issue**：`hrygo/inferbench#69`
> **目标模型**：`Qwen4-35B-A3B` **W4A8 量化版**：`Eco-Tech/Qwen4-35B-A3B-w4a8`（ModelScope；A2/A3 系列官方权重，`--quantization ascend`）
> **权重口径**：全篇**锁定 W4A8**，不设 BF16 / W4A8-MXFP 对照臂（依据见 §2.1「W4A8 量化口径」）
> **目标环境**：单机 **2 × 昇腾 910B3 64GB**（Atlas 800 A2 系列），`vLLM-Ascend` 专用镜像 `quay.io/ascend/vllm-ascend:qwen4-35b-a3b`
> **基线拓扑**：`TP=2 / DP=1 / EP 开启` + `MTP` 投机解码 + `max_model_len=262144`（256K）
> **方案定位**：以现场两卡初始化版本为 **Arm A（冻结基线）**，按严格单变量正交（OFAT）逐轮调优，产出可直接转为 InferBench Study / 实验规格的 A/B 方案与证据口径

---

## 一、目标、范围与约束

### 1.1 目标

1. 冻结一套可复现的 **2×910B3 两卡初始化版本**（镜像、权重、环境变量、启动参数、端口、冒烟与指纹），作为所有对照臂的基准（Arm A）。
2. 围绕**两卡资源边界**（单卡 64GB HBM、256K 上下文、无多副本路由）设计 6 轮单变量 A/B，回答四个问题：
   - 并发槽位、图捕获桶与 `max_num_batched_tokens` 在两卡上的容量拐点在哪里；
   - `gpu_memory_utilization` / KV 池 / HBM 安全裕度如何取，避免采样阶段 OOM 打死服务；
   - MTP 投机解码在不同并发档是正收益还是负收益，拐点在哪；
   - Engram CPU 卸载与 Prefix Caching 在两卡上是否值得，TTFT 与 HBM 如何取舍。
3. 给出目标场景下的终胜配置、P0/P1 门禁、同机同窗终局 PK 规则与回滚预案；方案评审通过后可直接转成 InferBench Study 规格执行。

### 1.2 范围边界

| 项 | 在范围内 | 说明 |
| :--- | :--- | :--- |
| 硬件 | 单机 `2 × 910B3 64GB` | 不扩展到双机 / 8 卡 / PD 分离 |
| 权重 | **锁定 `W4A8` 量化版**：`Eco-Tech/Qwen4-35B-A3B-w4a8` | 全轮唯一权重，不切换量化版本；`--quantization ascend`；48.9 GB tensor（`du` 约 46 GB）/ 14 分片；`BF16` 与 `w4a8-mxfp` 不在本方案范围（见 §2.1） |
| 上下文 | `256K`（262144）为基线 | 1M（1048576）为 8×910B3 标称能力；两卡 KV 池需在 `S2c` 摸顶确认实际可用上限 |
| 组件 | 容器内 `vLLM-Ascend` + Qwen4 专用镜像 | 不改生产网关、模型目录、凭据、路由；不改 `.dsh-version` |
| 范围外 | 多模态分辨率调优、PD 分离、多副本路由、量化方式对照（BF16 / W4A8-MXFP） | 仅在两卡基线稳定后作为后续独立议题 |

### 1.3 待确认口径（开工前锁定，不阻塞初稿）

- [ ] 现场**两卡初始化版本** `model.env` / `start_vllm.sh` 与本文 §2.2 方案 A 的差异（端口、`MAX_MODEL_LEN`、`MAX_NUM_SEQS`、`GPU_MEM_UTIL`、`ENGRAM_CPU_OFFLOAD` 等；MTP method 已按现场确认为 `qwen4_exp_mtp`），以现场文件为准并在附录 B 记录差异；
- [ ] 现场权重目录确认为 `Eco-Tech/Qwen4-35B-A3B-w4a8`（非 `-mxfp`、非 BF16）：核对 `config.json` 量化标识、14 分片与落盘体积（见 §2.1「W4A8 量化口径」校验命令），并把 `config.json` / index 的 SHA-256 写入指纹；
- [ ] 目标业务场景与初始 SLA（交互优先 or 吞吐优先、目标并发档、可接受 TTFT/TPOT）；**在 R0 冻结后由负责人确认并回填 P1 阈值，方案不预先虚构 SLA**；
- [ ] 是否有第二台同构 2 卡节点：有则 Arm A/Arm B 双机同窗背靠背；无则单机 ABBA 顺序对照（见 §3.1）；
- [ ] 宿主机可用 RAM（Engram CPU 卸载约需 20.5–41GB Host RAM 裕度）、`/dev/shm` 配额、CANN/HDK 实际版本；
- [ ] 本次实验是否允许 256K 长上下文压测（KV 池与 HBM 水位风险）与 30 分钟长稳窗口。

### 1.4 安全与合规红线

- 文档、脚本、结果、Commit、Issue 评论中**禁止**出现真实内网 IP、主机名、账号、密码、Token；本方案统一用 `LOCAL_IP`、`NIC_NAME`、`/path/to` 占位，仅 `127.0.0.1` 用于本机冒烟。
- 任何一轮出现单卡 HBM 峰值 `> 92%`、宿主机 OOM、服务进程被 OOM killer 杀死，立即停止该臂并回滚上一稳定配置。
- 仅经 A/B 部署目录（`/path/to/qwen4_deploy/{A,B}/`）中的 `model.env` / `start_vllm.sh` 切臂，禁止直接改容器内文件后不记录指纹；切臂前后必须留存指纹与日志。

---

## 二、两卡初始化基线（Arm A）

### 2.1 硬件、软件与物料规格

| 项 | 基线值 | 核验方式 / 备注 |
| :--- | :--- | :--- |
| 节点 | 单机 `2 × 910B3 64GB` | `npu-smi info` 确认 2 卡、Health 全 OK、`65536` HBM |
| 模型镜像 | `quay.io/ascend/vllm-ascend:qwen4-35b-a3b` | **必须用 Qwen4 专用 tag**，勿用 `v0.34.0rc1` 等通用 tag；记录 `RepoDigest` |
| 权重（唯一） | `Eco-Tech/Qwen4-35B-A3B-w4a8`（W4A8，48.9 GB tensor / `du` 约 46 GB，14 分片） | 落盘 `/path/to/models/Qwen4-35B-A3B-w4a8`；`QUANTIZATION=ascend`；全轮锁定，不与 BF16 混用 |
| 不适用权重 | `Eco-Tech/Qwen4-35B-A3B-w4a8-mxfp`（950DT 专用）、`Qwen/Qwen4-35B-A3B`（BF16，113.6 GB） | `w4a8-mxfp` 官方仅支持 950DT 系列，**910B3 不可用**；BF16 约 56.8 GB/卡，2×64GB 无 KV/CANN 余量，**两卡不可行** |
| CANN / HDK | 参考基线 `CANN 9.3.0` / `HDK 26.2.RC1`（`torch_npu 2.10.0.post7` + `vLLM v0.34.0` + `vLLM-Ascend v0.34.0rc1` 已内置于镜像） | 以现场 `npu-smi info`、`cat /usr/local/Ascend/ascend-toolkit/latest/version.cfg` 实际值为准并记录 |
| 宿主机资源 | CPU/RAM 满足容器与 Engram CPU 卸载；`/dev/shm` 按容器实际挂载核对 | `free -h`、`df -h /dev/shm`、`npu-smi info` 启动前采集快照 |
| 端口 | `PORT=8000`（容器内，官方 A2 默认） | `ss -lntp \| grep -E ':8000'` 确认无冲突；`/health`、`/v1/models`、`/metrics` 同端口；方案 A/B 同为 8000，**不可同机并行** |
| InferBench 纳管 | 该节点接入为在线节点；`npu-smi` / `/metrics` 可被采集 | 节点 ID 与 `host_ip` 记录在实验清单（不入库明文 IP） |

#### W4A8 量化口径（本方案全轮锁定）

1. **权重选型**：昇腾 910B3 属于 A2 系列，官方 vLLM-Ascend《Qwen4-35B-A3B（实验性支持）》在 A2/A3 上只提供 `Eco-Tech/Qwen4-35B-A3B-w4a8` 这一份量化权重（`--quantization ascend`）；`Eco-Tech/Qwen4-35B-A3B-w4a8-mxfp` 仅面向 950DT 系列，**910B3 不适用**；BF16 权重 113.6 GB tensor（约 56.8 GB/卡）在 2×64GB 上无 KV 与运行时余量，**两卡不可行**。因此 W4A8 是两卡基线的唯一权重，也是 Arm A 与所有实验臂的共同底料。
2. **权重事实与显存账**：`Eco-Tech/Qwen4-35B-A3B-w4a8`，48.9 GB tensor（`du` 约 46 GB），14 个分片；TP2 下每卡约承载 24.5 GB 权重（参考文章 8 卡 TP8 实测约 8.3 GB/卡，可作线性比例自检）。`--dtype bfloat16` 仍保留在启动参数中，用于非量化层与激活计算；**不得**把 `--quantization ascend` 改成 `bf16` 或留空，否则会按未量化权重加载并直接 OOM。
3. **量化损失先验（仅作先验，不作本机判据）**：参考文章在 8×910B3 同机同配置的 W4A8 vs BF16 A/B 显示——PPL 5.4044 → 5.6886（+5.3%，13 段配对检验 95% CI 约 [−2%, +8%]，未达统计显著）、20 题任务正确率与长上下文召回无差异、工具调用样本 20/24 vs 22/24（样本小只看趋势）；换来峰值吞吐 +13~15%、KV 容量 +27.5%、磁盘 −57%。因此本方案**不设量化对照臂**，W4A8 精度风险由 Q1 500 题、工具调用/结构化回归与 P0 红线兜底。
4. **落盘校验（开工前必做，防止误挂 BF16 或 `-mxfp` 目录）**：

```bash
MODEL_DIR=/path/to/models/Qwen4-35B-A3B-w4a8
du -sh "$MODEL_DIR"
ls -1 "$MODEL_DIR"/*.safetensors 2>/dev/null | wc -l   # 期望 14 个分片
grep -E 'quantization|quant_method|model_type|architectures' "$MODEL_DIR/config.json"
sha256sum "$MODEL_DIR/config.json" "$MODEL_DIR"/*.index.json > /path/to/qwen4_deploy/weight.sha256
```

> 校验结果与 `weight.sha256` 一并进入每臂指纹（§2.7）；切臂只允许改当前臂目录 `model.env` 与 `start_vllm.sh` 中的同一个变量，**不得**替换权重目录。若 Q1/工具调用回归异常且改动与权重无关，先复核本清单再排查参数。

### 2.2 方案 A（Arm A · 两卡初始化基线）：完整环境变量与启动参数

> 目录约定：方案 A 独立落在 `/path/to/qwen4_deploy/A/`（`model.env` + `start_vllm.sh`），方案 B 落在 `/path/to/qwen4_deploy/B/`，切臂只切换启动目录，避免交叉手改。容器内服务端口统一 **`8000`**（官方 A2 默认）。
> 现场两卡初始化版若与本方案不一致，**以现场为准改本方案并留差异记录**，其余轮次全部相对方案 A 做单变量变化。

**A.1 `model.env`（完整，全部字面值）**

```bash
# /path/to/qwen4_deploy/A/model.env —— 方案 A（Arm A 基线），2026-12-24
MODEL_PATH=/path/to/models/Qwen4-35B-A3B-w4a8
SERVED_NAME=qwen4-35b-a3b
PORT=8000

# --- 上下文与批处理 ---
MAX_MODEL_LEN=262144
MAX_NUM_SEQS=32
MAX_NUM_BATCHED_TOKENS=4096
GPU_MEM_UTIL=0.88

# --- 量化 / 并行（W4A8 权重固定 ascend，禁止改 bf16 或留空）---
QUANTIZATION=ascend
TP_SIZE=2
DP_SIZE=1
USE_EP=1

# --- 投机解码 ---
USE_MTP=1
MTP_TOKENS=3
MTP_METHOD=qwen4_exp_mtp          # 已按现场镜像确认锁定，勿改为 mtp

# --- 显存 / 缓存 / 图模式 ---
ENGRAM_CPU_OFFLOAD=1
DECODE_GRAPH_SIZES=1,2,4,8,16,32
ENABLE_PREFIX_CACHING=1
KV_CACHE_DTYPE=auto

# --- 算子与绑核（初始版保守关闭，后续轮次不默认打开）---
CPU_BINDING=false
FUSED_MC2=0
FUSE_NORM_QUANT=false
```

**A.2 容器内运行时环境变量（完整 `export`，全部字面值）**

```bash
# ---- 本机网络（占位符：部署前替换为实际值）----
export LOCAL_IP="<本机业务IP>"
export NIC_NAME="<本机业务网卡名>"

# ---- CANN / IR / ATB 环境（docker exec 不继承主进程环境，必须显式加载）----
set +u
[ -f /usr/local/Ascend/ascend-toolkit/set_env.sh ] && source /usr/local/Ascend/ascend-toolkit/set_env.sh
IR_ENV=$(ls -1 /usr/local/Ascend/cann-*/share/info/ascendnpu-ir/bin/set_env.sh 2>/dev/null | head -1 || true)
[ -n "${IR_ENV:-}" ] && source "$IR_ENV"
[ -f /usr/local/Ascend/nnal/atb/set_env.sh ] && source /usr/local/Ascend/nnal/atb/set_env.sh --cxx_abi=1
set -u

# ---- 设备与通信 ----
export ASCEND_RT_VISIBLE_DEVICES=0,1
export HCCL_OP_EXPANSION_MODE=AIV
export HCCL_IF_IP="$LOCAL_IP"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export HCCL_BUFFSIZE=1024
export HCCL_CONNECT_TIMEOUT=1200

# ---- vLLM / NPU 运行时 ----
export VLLM_USE_V2_MODEL_RUNNER=1
export VLLM_ENGINE_READY_TIMEOUT_S=4800
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=3000
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export OMP_PROC_BIND=false
export OMP_NUM_THREADS=10
export TASK_QUEUE_ENABLE=1
[ -f /usr/lib/aarch64-linux-gnu/libjemalloc.so.2 ] && \
  export LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}"
```

**A.3 完整启动参数（`vllm serve`，全部展开为字面值）**

```bash
vllm serve /path/to/models/Qwen4-35B-A3B-w4a8 \
  --host 0.0.0.0 \
  --port 8000 \
  --served-model-name qwen4-35b-a3b \
  --trust-remote-code \
  --dtype bfloat16 \
  --quantization ascend \
  --kv-cache-dtype auto \
  --tensor-parallel-size 2 \
  --data-parallel-size 1 \
  --enable-expert-parallel \
  --max-model-len 262144 \
  --max-num-seqs 32 \
  --max-num-batched-tokens 4096 \
  --gpu-memory-utilization 0.88 \
  --enable-prefix-caching \
  --async-scheduling \
  --enable-auto-tool-choice \
  --tool-call-parser qwen4 \
  --reasoning-parser qwen4 \
  --engram-config '{"cpu_offload":true,"dp_shared_memory":false}' \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","decode_cudagraph_capture_request_sizes":[1,2,4,8,16,32]}' \
  --speculative-config '{"method":"qwen4_exp_mtp","num_speculative_tokens":3,"enforce_eager":false}' \
  --additional-config '{"enable_cpu_binding":false,"enable_shared_expert_dp":true,"multistream_overlap_shared_expert":true,"enable_fused_mc2":0,"ascend_compilation_config":{"enable_npugraph_ex":true,"enable_static_kernel":false,"enable_super_kernel":false,"fuse_norm_quant":false}}'
```

> 落地脚本 `start_vllm.sh` = A.2（CANN/运行时）+ `set -a; source /path/to/qwen4_deploy/A/model.env; set +a` + A.3。为避免改一处漏一处，脚本里 A.3 的参数值引用 A.1 同名变量（如 `--port "$PORT"`、`--max-num-seqs "$MAX_NUM_SEQS"`，JSON 中的枚举同理），本文写成字面值用于核对与手工单次启动；脚本与 `model.env` 取值一致性由指纹与 `diff` 校验（§2.7、§3.2）。

### 2.3 方案 B（Arm B · R1a 并发槽位对照代表档）：完整环境变量与启动参数

> 方案 B 是首轮 **R1a** 的对照代表档：相对方案 A **唯一改动 `MAX_NUM_SEQS 32 → 48`**，并同步把 `DECODE_GRAPH_SIZES` 覆盖到 48（图捕获桶上限必须 `≥ MAX_NUM_SEQS`，否则未覆盖并发回退 eager）；其余环境变量、权重、镜像、端口与方案 A 完全一致。R2–R6 的 Arm B 仍以方案 A 为底，按 §4 轮次表只改一个变量。
> 两方案端口同为 `8000`：**同机不得同时起 A/B**（端口冲突），单机按 ABBA 顺序切臂（§3.1）；双机则各起一套互不影响。

**B.1 `model.env`（完整，全部字面值）**

```bash
# /path/to/qwen4_deploy/B/model.env —— 方案 B（R1a 对照臂），2026-12-24
MODEL_PATH=/path/to/models/Qwen4-35B-A3B-w4a8
SERVED_NAME=qwen4-35b-a3b
PORT=8000

# --- 上下文与批处理 ---
MAX_MODEL_LEN=262144
MAX_NUM_SEQS=48
MAX_NUM_BATCHED_TOKENS=4096
GPU_MEM_UTIL=0.88

# --- 量化 / 并行（W4A8 权重固定 ascend，禁止改 bf16 或留空）---
QUANTIZATION=ascend
TP_SIZE=2
DP_SIZE=1
USE_EP=1

# --- 投机解码 ---
USE_MTP=1
MTP_TOKENS=3
MTP_METHOD=qwen4_exp_mtp          # 已按现场镜像确认锁定，勿改为 mtp

# --- 显存 / 缓存 / 图模式 ---
ENGRAM_CPU_OFFLOAD=1
DECODE_GRAPH_SIZES=1,2,4,8,16,32,48
ENABLE_PREFIX_CACHING=1
KV_CACHE_DTYPE=auto

# --- 算子与绑核（初始版保守关闭，后续轮次不默认打开）---
CPU_BINDING=false
FUSED_MC2=0
FUSE_NORM_QUANT=false
```

**B.2 容器内运行时环境变量（完整 `export`，与方案 A 相同）**

```bash
# ---- 本机网络（占位符：部署前替换为实际值）----
export LOCAL_IP="<本机业务IP>"
export NIC_NAME="<本机业务网卡名>"

# ---- CANN / IR / ATB 环境（docker exec 不继承主进程环境，必须显式加载）----
set +u
[ -f /usr/local/Ascend/ascend-toolkit/set_env.sh ] && source /usr/local/Ascend/ascend-toolkit/set_env.sh
IR_ENV=$(ls -1 /usr/local/Ascend/cann-*/share/info/ascendnpu-ir/bin/set_env.sh 2>/dev/null | head -1 || true)
[ -n "${IR_ENV:-}" ] && source "$IR_ENV"
[ -f /usr/local/Ascend/nnal/atb/set_env.sh ] && source /usr/local/Ascend/nnal/atb/set_env.sh --cxx_abi=1
set -u

# ---- 设备与通信 ----
export ASCEND_RT_VISIBLE_DEVICES=0,1
export HCCL_OP_EXPANSION_MODE=AIV
export HCCL_IF_IP="$LOCAL_IP"
export GLOO_SOCKET_IFNAME="$NIC_NAME"
export TP_SOCKET_IFNAME="$NIC_NAME"
export HCCL_SOCKET_IFNAME="$NIC_NAME"
export HCCL_BUFFSIZE=1024
export HCCL_CONNECT_TIMEOUT=1200

# ---- vLLM / NPU 运行时 ----
export VLLM_USE_V2_MODEL_RUNNER=1
export VLLM_ENGINE_READY_TIMEOUT_S=4800
export VLLM_EXECUTE_MODEL_TIMEOUT_SECONDS=3000
export PYTORCH_NPU_ALLOC_CONF=expandable_segments:True
export OMP_PROC_BIND=false
export OMP_NUM_THREADS=10
export TASK_QUEUE_ENABLE=1
[ -f /usr/lib/aarch64-linux-gnu/libjemalloc.so.2 ] && \
  export LD_PRELOAD="/usr/lib/aarch64-linux-gnu/libjemalloc.so.2${LD_PRELOAD:+:$LD_PRELOAD}"
```

**B.3 完整启动参数（`vllm serve`，全部展开为字面值）**

```bash
vllm serve /path/to/models/Qwen4-35B-A3B-w4a8 \
  --host 0.0.0.0 \
  --port 8000 \
  --served-model-name qwen4-35b-a3b \
  --trust-remote-code \
  --dtype bfloat16 \
  --quantization ascend \
  --kv-cache-dtype auto \
  --tensor-parallel-size 2 \
  --data-parallel-size 1 \
  --enable-expert-parallel \
  --max-model-len 262144 \
  --max-num-seqs 48 \
  --max-num-batched-tokens 4096 \
  --gpu-memory-utilization 0.88 \
  --enable-prefix-caching \
  --async-scheduling \
  --enable-auto-tool-choice \
  --tool-call-parser qwen4 \
  --reasoning-parser qwen4 \
  --engram-config '{"cpu_offload":true,"dp_shared_memory":false}' \
  --compilation-config '{"cudagraph_mode":"FULL_DECODE_ONLY","decode_cudagraph_capture_request_sizes":[1,2,4,8,16,32,48]}' \
  --speculative-config '{"method":"qwen4_exp_mtp","num_speculative_tokens":3,"enforce_eager":false}' \
  --additional-config '{"enable_cpu_binding":false,"enable_shared_expert_dp":true,"multistream_overlap_shared_expert":true,"enable_fused_mc2":0,"ascend_compilation_config":{"enable_npugraph_ex":true,"enable_static_kernel":false,"enable_super_kernel":false,"fuse_norm_quant":false}}'
```

> 与方案 A 的差异仅两处：`--max-num-seqs 48` 与 `--compilation-config` 中的捕获桶多出 `48`（对应 B.1 的 `MAX_NUM_SEQS`、`DECODE_GRAPH_SIZES`）；落地脚本规则与方案 A 相同（`start_vllm.sh` 引用 B.1 同名变量）。

### 2.4 基线取值依据与注意

1. `TP_SIZE=2` 为本方案核心：两卡各承载一半 W4A8 权重（48.9 GB ÷ 2 ≈ 24.5 GB/卡），余量留给 KV 池、CANN/HCCL 与采样临时显存。
2. `MAX_MODEL_LEN=262144`、`MAX_NUM_SEQS=32`、`MAX_NUM_BATCHED_TOKENS=4096`、`GPU_MEM_UTIL=0.88` 对齐 A2 官方两卡稳态基线（见 `05_昇腾910B_双机16卡_Qwen4-35B-A3B与小模型_第四范式K8s部署方案`），先保守跑通再逐轮上调。
3. `DECODE_GRAPH_SIZES` 最大值必须 `>= MAX_NUM_SEQS`；方案 A 为 `32`、方案 B 为 `48`；R1/R2 改并发时必须同步确认覆盖（否则未覆盖并发回退 eager，吞吐显著下降）。
4. `GPU_MEM_UTIL=0.90` 与高 `MAX_NUM_SEQS` 组合在采样阶段（`npu_top_k_top_p` 按 batch 分配临时显存）可能直接 OOM；安全组合按 R3 实测确认。
5. MTP 的 `method` **已按现场镜像确认锁定为 `qwen4_exp_mtp`**（与参考文章一致，方案 A/B 及 R4 全部臂统一使用该写法）；官方 A2 文档示例写 `mtp` 仅作备查，本方案不采用。若后续更换镜像 tag 后启动报 `method` 校验失败，再以 `vllm serve --help` / 镜像内 parser 名为准，并将变更记入指纹与切臂记录。
6. `ENGRAM_CPU_OFFLOAD=1` 将约 20.5B 的逐层 N-gram 嵌入表卸载到主机内存（参考消耗 20.5–41GB Host RAM），两卡 HBM 紧张时优先开启；R5 再验证 `0` 的代价。若宿主机可用 RAM 不足，基线直接锁定 `1`，并在附录 B 记录 `0` 不可测。
7. 两卡上不要传 `--mamba-cache-mode align`（Qwen4 0-day 镜像未支持，会报 `unrecognized argument` 启动失败）。
8. 端口统一 `8000`（容器内，`--net=host` 直连；A/B 同端口，不可同机并行），与官方 A2 示例一致；如与宿主已有服务冲突，需先在启动前 `ss -lntp | grep :8000` 确认，并同步改 A/B 两套 `PORT`/`--port` 与全部冒烟/指纹脚本中的 URL。

### 2.5 启动/重启要点

```bash
# 0) 选臂：ARM=A 或 ARM=B（切臂只换启动目录，不改对方目录）
ARM=A
DEPLOY_DIR="/path/to/qwen4_deploy/${ARM}"

# 1) 清理旧进程：方括号写法避免 pkill 杀掉自身 shell，导致孤儿 worker 留在卡上
docker exec vllm-qwen4-35b-a3b bash -c \
  'pkill -9 -f "[v]llm serve"; pkill -9 -f "[V]LLM::Worker"; pkill -9 -f "[E]ngineCore"' 2>/dev/null || true
sleep 3
# 2) 若本次改过挂载/参数需重建容器，按 docker run 模板重建；否则至少 docker restart 容器
docker restart vllm-qwen4-35b-a3b && sleep 15
# 3) 核验残留 HBM 已回落到空闲基线（参考约 3457/65536，以本机实测空闲值为准）
npu-smi info | grep -oE '[0-9]+ ?/ ?65536'
# 4) 启动当前臂并等待启动判据
: > "$DEPLOY_DIR/server.log"
docker exec -d vllm-qwen4-35b-a3b bash -c \
  "nohup bash $DEPLOY_DIR/start_vllm.sh >> $DEPLOY_DIR/server.log 2>&1 &"
# 判据：出现 "INFO: Application startup complete." 且记录 "NPU KV cache size: <N> tokens"
```

### 2.6 基线六项冒烟 + 推理语义确认

```bash
# 1) 健康检查（期望 HTTP 200）
curl -s http://127.0.0.1:8000/health -o /dev/null -w '%{http_code}\n'

# 2) 模型信息（期望返回 qwen4-35b-a3b，max_model_len=262144）
curl -s http://127.0.0.1:8000/v1/models | python3 -m json.tool

# 3) 基础对话（显式关闭思考模式）
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-a3b",
       "messages":[{"role":"user","content":"用一句话介绍你自己"}],
       "max_tokens":256,"temperature":0,
       "chat_template_kwargs":{"enable_thinking":false}}'

# 4) 结构化输出（response_format=json_schema，期望合法 JSON）
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-a3b",
       "messages":[{"role":"user","content":"事件：某 IP 在 5 分钟内 SSH 失败登录 47 次，账号 root。"}],
       "max_tokens":600,"temperature":0,
       "chat_template_kwargs":{"enable_thinking":false},
       "response_format":{"type":"json_schema","json_schema":{"name":"t","schema":{
         "type":"object",
         "properties":{"verdict":{"type":"string"},"risk_level":{"type":"string"},
                         "evidence":{"type":"array","items":{"type":"string"}}},
         "required":["verdict","risk_level","evidence"]}}}}'

# 5) 工具调用（期望 tool_calls 结构合法、参数为合法 JSON）
curl -s http://127.0.0.1:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-a3b",
       "messages":[{"role":"user","content":"查一下 203.0.113.10 的信誉"}],
       "max_tokens":256,"temperature":0,
       "chat_template_kwargs":{"enable_thinking":false},
       "tools":[{"type":"function","function":{"name":"query_intel",
         "description":"查询 IP 威胁情报",
         "parameters":{"type":"object","properties":{"ip":{"type":"string"}},"required":["ip"]}}}],
       "tool_choice":"auto"}'

# 6) 资源与遥测
npu-smi info | grep -oE '[0-9]+ ?/ ?65536'
curl -s http://127.0.0.1:8000/metrics | grep -E 'vllm:|npu' | head -20
```

**推理语义注意（必须写入所有脚本与评测器）**：

1. Qwen4 默认开启思考模式；性能压测与辅助任务统一传 `"chat_template_kwargs":{"enable_thinking":false}`，**不要用 `preserve_thinking:false`**（它不影响是否思考）。
2. 本镜像思考字段名为 **`reasoning`**，不是 `reasoning_content`；答案在 `message.content`。客户端/判分器读取时需做字段兼容，否则 Q1 会误判。
3. `max_tokens` 要给够：简单问答 256、日志分析 2048、长代码/结构化输出 4096–8192；评测口径统一 `max_tokens=2048` 等按 Q1 协议执行。

### 2.7 基线冻结与运行指纹

每个臂启动后、压测前生成一份只读指纹目录，随所有结果归档（不写真实 IP/主机名）：

```bash
ARM=A   # 当前臂：A 或 B
DEPLOY_DIR="/path/to/qwen4_deploy/$ARM"
FP_DIR="/path/to/qwen4_ab_results/fingerprints/$(date +%Y%m%dT%H%M%S)_$ARM"
mkdir -p "$FP_DIR"
date -Is > "$FP_DIR/timestamp.txt"
docker inspect vllm-qwen4-35b-a3b --format '{{.Image}} {{.Config.Image}}' > "$FP_DIR/image.txt"
docker image inspect quay.io/ascend/vllm-ascend:qwen4-35b-a3b --format '{{json .RepoDigests}}' >> "$FP_DIR/image.txt"
sha256sum "$DEPLOY_DIR/model.env" "$DEPLOY_DIR/start_vllm.sh" > "$FP_DIR/scripts.sha256"
sha256sum /path/to/models/Qwen4-35B-A3B-w4a8/config.json /path/to/models/Qwen4-35B-A3B-w4a8/*.index.json > "$FP_DIR/weight.sha256"
du -sh /path/to/models/Qwen4-35B-A3B-w4a8 > "$FP_DIR/weight-size.txt"
npu-smi info > "$FP_DIR/npu-smi-$(date +%Y%m%dT%H%M%S).txt"
free -h > "$FP_DIR/host-memory.txt"
df -h /dev/shm > "$FP_DIR/shm.txt"
curl -s http://127.0.0.1:8000/v1/models > "$FP_DIR/v1-models.json"
grep -E 'Application startup complete|NPU KV cache size' "$DEPLOY_DIR/server.log" | tail -5 > "$FP_DIR/startup.txt"
```

指纹至少包含：镜像 `RepoDigest`、权重 repo（`Eco-Tech/Qwen4-35B-A3B-w4a8`）/量化方式（`ascend`）/分片数与落盘体积、`config.json` 与 index 的 SHA-256、当前臂目录的 `model.env` 与 `start_vllm.sh` SHA-256、CANN/HDK 版本、`TP/DP/EP`、`MAX_MODEL_LEN/MAX_NUM_SEQS/MAX_NUM_BATCHED_TOKENS/GPU_MEM_UTIL/MTP/ENGRAM/PREFIX`、`NPU KV cache size`、`npu-smi` 基线（启动前后）。
---

## 三、实验隔离纪律与切臂 SOP

### 3.1 对照方式

- **首选（有第二台同构 2 卡节点）**：Arm A 固定在 Node A（冻结基线不动），Node B 上逐轮只改 1 个变量；两臂同时间窗背靠背执行同一套件，锁掉昼夜负载/温度漂移。
- **退路（单机 2 卡）**：采用 **ABBA 顺序交替**：`A → B → B → A`，每轮至少 2 个 A 端点夹住 B；A 漂移超过 R0 实测变异系数（阈值见 §6）则该轮无效重测。禁止在同一个常驻服务进程内不重启直接改参数（KV/图捕获/编译缓存状态会污染结果）。

### 3.2 切臂 SOP（每臂强制执行）

1. **停机与冷却**：按 §2.5 清理 `vllm serve` / `VLLM::Worker` / `EngineCore` → `docker restart` → 等待 30–60s → `npu-smi info` 确认每卡残余 HBM 回到空闲基线（残留 `< 1%` 卡容，参考约 3.4GiB/卡；若残留异常升高，检查孤儿 worker）。
2. **改动声明**：只允许改当前臂目录（`/path/to/qwen4_deploy/<A|B>/`）中 `model.env` 与 `start_vllm.sh` 的同一个变量（轮次表明确项；两处同改，脚本里的 JSON 枚举同步），另一臂目录保持不动；改动前后记录 `diff -u` 与 `sha256sum`。
3. **参数/镜像指纹断言**：依赖 R0 冻结的指纹清单核验镜像/权重/启动脚本/环境变量；不一致直接中止该臂。
4. **冷启动**：启动服务，等到 `Application startup complete` 与 `NPU KV cache size` 日志出现；记录冷启动耗时与 KV 池 tokens。
5. **缓存清空与预热**：切换后重建服务进程（清空 Prefix Cache / 编译缓存状态）；正式压测前执行固定 warmup（每档并发 2–3 个请求或按套件要求），warmup 结果**不计入**指标。
6. **执行与采集**：按 §5 套件顺序执行，先短后长、先低并发后高并发，每个测量点留存原始 JSON/CSV + 时间戳 + 日志切片；全程 T1 遥测开启（`npu-smi` 采样间隔 ≤ 5s，抓 `/metrics`）。
7. **收尾**：记录终态 `/health`、失败请求数、日志中的 `retract`/OOM/异常关键字；恢复或保持下一臂配置。

### 3.3 公共不变量（所有轮次统一锁定）

| 项 | 锁定值 / 做法 |
| :--- | :--- |
| 压测数据 | 固定 `random` 数据集口径（与参考文章一致）；长度、比例、请求数按 §5 套件定义；同一臂重复运行使用不同 seed 轮换但记录 seed |
| 采样与输出 | 性能测试 `temperature=0`/固定随机种子，`ignore_eos` 按套件统一（S2b/S4 开启），`stream=true`，非思考模式（除 Q1 按协议） |
| 并发与请求数 | 每个并发档请求数 ≥ `max(256, 8×C)`，预热请求剔除；关键档位（R0 与终胜 PK）重复 3 次取中位数 |
| 同机同窗 | 同一台节点、同一时间窗、同镜像、同权重、同 CANN/驱动；实验期间禁止其他占卡任务 |
| 评测口径 | Q1 固定 `temperature=0.0, seed=42, thinking_budget=256, max_tokens=2048`，`stream=true`，`include_usage=true`，`concurrency=1`，题库 `builtin-500-v1` |
| 记录口径 | 每个数据点记录：臂名、轮次、R 编号、参数快照、并发 C、输入/输出长度、TTFT P50/P95、TPOT P50/P95、请求吞吐、输出 tok/s、错误数、驱逐/重试数、HBM 峰值（每卡）、AICore 利用率、KV 池 tokens、spec 接受率（MTP 开启时） |

---

## 四、A/B 调优轮次矩阵（严格单变量 OFAT）

> 约定：表格中“相对 Arm A 的唯一改动变量”是唯一允许变化的参数；其余全部保持 §2.2 方案 A 基线或上一轮冻结值。每轮先通过 P0 红线，再按“采纳门槛”决定是否替换基线进入下一轮。

| 轮次 | 实验主题 | Arm B 唯一改动变量（相对 Arm A） | 观测套件与指标 | 采纳门槛 / 决策规则 |
| :---: | :--- | :--- | :--- | :--- |
| **R0** | 基线冻结与可重复性 | 无（Arm A 重复 2 次：A1/A2，A1 后置冷重启再跑 A2） | S1 全并发扫频（`1K in / 256 out`，`C=1/4/8/16/32`）、S2a（32K/128K/256K 冷 Prefill）、S2b（32K→64K 热解码）、T1 | 记录各指标均值/极差；A1/A2 偏差超过 10% 的点标记为“不稳定点”，后续以 3 次中位数裁决；确定本机变异系数与 HBM 空闲基线 |
| **R1a** | 并发槽位寻优 | `MAX_NUM_SEQS`：`32` → `16` → `48`（`DECODE_GRAPH_SIZES` 保持覆盖到最大档位，先统一到 `1,2,4,8,16,32,48` 避免图捕获不覆盖引入混杂） | S1 各并发档 Goodput、TTFT P95、TPOT P95、失败/驱逐数、HBM 峰值；S3 超卖混合 | 在零错误、零驱逐、HBM 峰值 `≤ 92%` 前提下，目标并发档 Goodput 相对 Arm A 提升 `≥ 10%` 且 TPOT P95 回退 `≤ 10%`；否则保留 `32`。若 48 触发 OOM/驱逐，直接淘汰并记录拐点 |
| **R1b** | 图捕获桶覆盖精调 | 固定 R1a 胜出 `MAX_NUM_SEQS`，扫 `DECODE_GRAPH_SIZES` 上限：仅覆盖至胜出并发 vs 多覆盖一档（如 `32` vs `48`，确保最大值 ≥ `MAX_NUM_SEQS`） | S1 热 TPOT P95、吞吐、图捕获后启动显存 | 多覆盖不带来 `> 5%` 吞吐/尾延迟收益即选更小集合，减少捕获时间与显存开销；禁止覆盖上限小于 `MAX_NUM_SEQS` |
| **R2** | 批处理 token 上限寻优 | `MAX_NUM_BATCHED_TOKENS`：`4096` → `8192` → `16384`（固定 R1 胜出配置；若出现 HBM 压力则回退上一档） | S1 高并发 Goodput、S2a 长 Prefill TTFT、S2b 热 TPOT P95、HBM 峰值、日志是否出现调度告警 | 目标并发档 Goodput 提升 `≥ 5%` 且 TTFT P95/TPOT P95 无明显回退（`≤ 10%`）、HBM 峰值 `≤ 88%`（黄区以上仅作观察，不采纳） |
| **R3** | 显存利用率与 KV 裕度 | `GPU_MEM_UTIL`：`0.88` → `0.85` → `0.90`（每档与 R1/R2 胜出并发/批处理组合做安全配对；`0.90` 若触发 OOM 直接淘汰） | 启动 `NPU KV cache size`、S1 最大并发档、S2c KV 墙、HBM 峰值（启动时 + 压测中）、OOM/采样失败计数 | 以“最高并发档连续 3 次零 OOM + HBM 峰值 `≤ 92%` + KV 池满足 S2c 目标上下文”为硬条件；在同满足条件下选 KV 容量更大且不牺牲目标 SLA 的档 |
| **R4** | MTP 投机解码寻优 | `USE_MTP/MTP_TOKENS`：`1/3` → `1/1` → `0/0`（`0` 为**无投机金标准臂**，必须测）；固定 R1–R3 胜出配置 | S2b 热 TPOT P50/P95、单流 TPOT、S1 各并发吞吐、`spec` 接受率/接受长度（`/metrics` 或日志）、S3 高并发退化、Q1 功能性抽查 | 相对无投机金标准臂：低/中并发 TPOT P95 改善 `≥ 10%` 且高并发目标档不退化（吞吐回退 `≤ 5%`）；若高并发出现退化拐点，记录拐点并按目标场景选步长（高并发崩则降为 1 或关闭） |
| **R5** | Engram CPU 卸载对照 | `ENGRAM_CPU_OFFLOAD`：`1` → `0`（前提：热启动后宿主机可用 RAM 足够承载约 20.5–41GB 表，且 `free -h` 不触发 swap；不可测则标 N/A） | S1 并发吞吐、S2a TTFT、启动 `NPU KV cache size`、HBM 峰值、Host RAM 水位、S2c 可用上下文 | HBM 峰值仍 `≤ 92%`、Host RAM 不 OOM/不 swap；若卸载到 HBM 换取 TTFT 改善且 KV 池缩水仍满足目标上下文，则按目标场景决策；资源不允许时保持 `1` |
| **R6** | Prefix Caching 对照 | `ENABLE_PREFIX_CACHING`：`1` → `0`（用 `--no-enable-prefix-caching` 关闭，先以镜像 `--help` 确认开关名） | S2d 共享 6K System Prompt 16 并发 TTFT P50/P95 与缓存命中率、S3 混合负载、S1 常规吞吐 | S2d 前缀命中率相对关闭臂明显提升（目标 `≥ 85%`，以 R0 基线实际命中口径为准），且 S1/S3 不明显退化（回退 `≤ 5%`）；否则回退默认 |

> **量化维度不设对照臂**：全轮锁定 W4A8（`Eco-Tech/Qwen4-35B-A3B-w4a8`），不改 `QUANTIZATION`、不换权重目录。`w4a8-mxfp` 仅支持 950DT、BF16 在 2×64GB 上不可行，均不在本方案内；若后续获得 4/8 卡或 950DT 环境，量化/精度对照另立实验，不与本 2 卡结果横比。

**可选补充（非必做，只有前 6 轮收敛后仍有预算才启动）**：

- `ASYNC_SCHEDULING` 开/关、`CPU_BINDING`、融合算子小开关（`FUSED_MC2` / `FUSE_NORM_QUANT`）等，只做单变量小扫，不得与 R1–R6 混轮；
- 多模态输入配额（`--limit-mm-per-prompt`）与 `max_model_len` 升降（131072 vs 262144）影响 KV 池与长文能力，按业务是否需要 256K 再决定，不在本轮主线混入。

---

## 五、统一测试套件（两卡口径）

> 所有套件以 OpenAI 兼容端点 `http://<NODE_IP>:<PORT>/v1` 为被测目标，通过 InferBench `remote` 发压（证据仓归档）；可辅以容器内 `vllm bench serve` 交叉核对（参考文章口径：random 数据集、每档 384 请求、`stream=true`）。以下参数为两卡基线口径，正式执行前在附录 B 与负责人确认一次。

| 套件 | 场景定义（两卡口径） | 核心指标 | 验证目标 / 说明 |
| :--- | :--- | :--- | :--- |
| **S1** | 短文全并发 Goodput 扫频：`1K in / 256 out`，`C = 1 / 4 / 8 / 16 / 32 / 48`（最多到 R1 允许上限），每档预热后正式 ≥ `max(256, 8C)` 请求 | 输出 tok/s、req/s、TTFT P50/P95、TPOT P50/P95、错误/驱逐数 | 刻画并发-吞吐-延迟曲线与两卡饱和点；是 R1a/R2 主判据（参考文章 8 卡峰值在 c=192，本机以实测为准，不照搬） |
| **S2a** | 单路冷 Prefill：`C=1`，输入 `32K`、`128K`、`256K`，输出短（`16`–`64` tokens） | 冷 TTFT P50/P95、prefill tok/s、首 token 成功率 | 验证两卡长 prefill 是否稳定、是否触及 KV/超时；用于 R2/R3 的 TTFT 约束（参考文章 8 卡 212K≈14.9s、532K≈44.4s，仅作级联参考） |
| **S2b** | 长程热解码主场景：`32K in / 2K out`（必要时扩 `64K in / 2K out`），`C=4` 与 `C=8`，`20` 轮，`ignore_eos=true` | 热 TPOT P50/P95、ITL P95、decode tok/s、MTP 接受率/接受长度、TPOT 漂移 | R4 主判据；同时观察两卡在 32K/64K 上下文的 `NPU KV cache` 压力；目标 TPOT 阈值在 R0 冻结后回填（不事先虚构） |
| **S2c** | KV 墙摸顶：`C=1` 与 `C=8`，输入从 `32K → 64K → 128K → 256K` 逐档递增（每档直到完成或失败/驱逐） | 最大稳定上下文、`NPU KV cache size`、失败/驱逐/超时、HBM 峰值、TTFT 增幅 | 回答“两卡 256K 能撑到多大并发/上下文”；为 R3/R5 显存决策提供硬边界；不得以失败后继续加压的数据作采纳依据 |
| **S2d** | 共享 `6K` System Prompt 热点场：16 路独立会话（`C=16`），共享同一 6K 系统提示 + 不同用户问题 | TTFT P50/P95、Prefix Cache 命中率（`/metrics`）、有效输出 tok/s | R6 主判据；两卡单实例无多副本路由，重点看本机 prefix cache 命中与 TTFT 降幅（参考文章 8 卡命中后 TTFT 1157→664ms，作量级参考） |
| **S3** | 超卖长短混合公平性：总并发 `C=32`（及 R1 允许的 `48`），`50%` 短文 `1K/256` + `50%` 长文 `32K/256`，同一随机到达窗 | 短请求 TTFT P95 相对 S1 同并发恶化幅度、失败/驱逐、长文完成率、总 Goodput | 短请求 TTFT P95 恶化 `≤ 20%`、零驱逐、长文完成率 100%；检验高并发下是否“长文饿死短文” |
| **S4** | 终胜配置 `30min` 长稳 + 极限上下文摸顶：目标并发（建议 `C=32`，若 R1 胜出更高则以胜出档）持续 30min，前/后各做一次 `256K` 上下文摸顶 | 每 5min 采样：TTFT/TPOT、错误率、HBM 峰值（每卡）、Host RAM、AICore/功率/温度、KV 命中、驱逐数、服务重启次数 | 零错误、零驱逐、无延迟漂移（末 10min TPOT P95 相对 T+5min 漂移 `≤ 10%`）、HBM 无持续增长（泄漏迹象 `> 2%` 视为异常）、`/health` 正常 |
| **Q1** | 智力与功能回归：`builtin-500-v1` 500 题（`intel-question-bank-500`），`temperature=0.0, seed=42, thinking_budget=256, max_tokens=2048`，`stream=true, include_usage=true, concurrency=1`，`IntelSandboxScorer v2.4` / `quality-policy-v1` | 通过率（总/维度 breakdown）、HTTP 正常数、截断、空答、`</think>` 泄漏、U+FFFD、工具调用/并行调用格式 | 外部锚点：`intel-500-qwen4-omlx-20261222`（`Qwen4-35B-A3B-oQ4e-mtp` on oMLX，456/500=91.2%，0 截断/0 空答/0 `</think>` 泄漏）；跨运行时/量化不可直接等同，**主判定以本机 Arm A vs 终胜臂同口径对比为准**；Q1 全量在 R0 Arm A 与终胜配置各跑一次，中间轮次做定向功能性抽查（结构化 JSON + 工具调用 24 次 + 关键探针） |
| **T1** | 全程遥测 | `npu-smi info`（每卡 HBM/利用率/功率/温度/Health）、宿主机 `free`/`/dev/shm`/load、引擎 `/health` 与 `/metrics`（`vllm:` 前缀）、日志关键字（OOM/error/retract） | 每次测试全程开启；采样间隔 ≤5s（HBM/利用率/功率），日志与指标随臂归档；作为所有轮次 P0 红线取证 |

**Q1 附加功能性回归（必做，不计入 500 题通过率）**：

1. 工具调用格式：`tool_calls` 结构合法、参数为合法 JSON；单工具 24 次样本（参考文章 W4A8 20/24，样本小仅作趋势）；多轮拿到工具结果后续跑正常。
2. 结构化输出：自由文本 JSON 合法率 vs `response_format=json_schema` 合法率，记录 TPOT 代价（参考文章：自由文本合法率 17%–30%，`json_schema` 100%、TPOT +25%–40%）。
3. 思考模式开关：`enable_thinking=true/false` 单步延迟差（参考文章 1.12s→1.83s，+63%），确认默认压测关闭思考模式的口径；`reasoning` 字段可读。
4. `</think>` 泄漏、`U+FFFD` 乱码、空答、并发标识符复述探针（防并发单字符篡改）。

---

## 六、P0/P1 门禁与终局收敛

### 6.1 P0 淘汰红线（任一命中立即淘汰该臂并回滚）

1. 任一请求报错（非零错误率）、或出现非偶发 HTTP 5xx/连接中断；`num_retracted_reqs > 0` 或发生请求抢占驱逐；
2. 单卡 HBM 峰值 `> 92%`，或触发宿主机 OOM / cgroup OOMKill / 进程被杀；
3. 出现 `</think>` 泄漏、`U+FFFD` 乱码、空答（空 `content`）、并发标识符篡改；
4. 工具调用格式退化（`tool_calls` 非法 JSON、必填字段缺失）或 Q1 通过率相对 Arm A 回退 `≥ 2pp`；
5. 服务 `/health` 异常、启动/预热超时、KV cache 初始化失败、图捕获失败；
6. 切臂后指纹与声明不一致（镜像/权重/环境变量/脚本被非预期修改）。

### 6.2 P1 SLO 与采纳规则（在 R0 冻结后回填数值）

> 不预先虚构 SLA。R0 完成后，以 Arm A 在目标并发档的实测值为基准回填下表“绿区/黄区/红区”绝对阈值；在此之前使用相对规则裁决。

| 指标 | 绿区（优先采纳） | 黄区（条件采纳） | 红区（淘汰/回退） |
| :--- | :--- | :--- | :--- |
| 热 TPOT P95（S2b 目标并发） | 相对 Arm A 改善 `≥ 10%`（绝对阈值待 R0 回填） | 相对 Arm A 变化在 `±10%` 内 | 回退 `> 10%` |
| 热 TTFT P95 / 冷 Prefill TTFT（S2a/S2d） | 相对 Arm A 改善或持平（`≤ 5%` 回退） | 回退 `5%–10%` | 回退 `> 10%` |
| 目标并发 Goodput（S1，输出 tok/s） | 相对 Arm A 提升 `≥ 10%` | 提升 `0%–10%` | 下降 `> 0%` |
| Prefix Cache 命中率（S2d） | `≥ 85%` | `70%–85%` | `< 70%` 或 TTFT 明显恶化 |
| 单卡 HBM 峰值 | `≤ 88%` | `88%–92%` | `> 92%`（P0 硬线） |
| 错误/驱逐/失败 | `0` | 不允许（偶发也需定位） | `> 0`（P0 硬线） |

**各轮采纳门槛**（与 §4 一致，汇总核对）：

- `R1a/R1b`：目标并发 Goodput 提升且 P0 全绿；图捕获上限必须覆盖 `MAX_NUM_SEQS`；
- `R2`：批处理上限提升在目标并发上带来 `≥ 5%` Goodput 且不破坏 TTFT/TPOT 与 HBM 黄区上限；
- `R3`：连续 3 次零 OOM + HBM 峰值 `≤ 92%` + S2c KV 墙满足目标上下文；
- `R4`：相对无投机 `0/0` 臂低/中并发 TPOT P95 改善 `≥ 10%`，高并发目标档不退化（Goodput 回退 `≤ 5%`）；记录退化拐点；
- `R5/R6`：资源不 OOM/不 swap；R6 命中率与 S2d TTFT 达标且 S1/S3 回退 `≤ 5%`；
- 任意轮不达标：**保留原基线**，在结果报告记录“负结果 + 原因 + 数据”，不得为了收敛强行选负收益臂。

### 6.3 终局同台 PK 与收敛

1. 从 R0–R6 选出 2–3 个候选配置（通常为：Arm A 基线、MTP 最优臂、容量/吞吐最优臂；若某个变量与基线一致则不重复）。
2. **同台 PK 方式**：
   - 双机同构：两台同窗背靠背跑 S1/S2b/S3，交换角色复测一轮；
   - 单机：`ABBA` 顺序，每个候选 3 轮完整 S1+S2b（中位数），同一时段、同一套件、同一指纹校验。
3. **裁决权重（需在 R0 后确认目标场景）**：
   - 交互/Agent 场景优先：TPOT P95 权重 40%、TTFT P95 权重 25%、S3 混合稳定性 15%、Goodput 20%；
   - 吞吐/批处理优先：Goodput 40%、TPOT P95 20%、TTFT P95 15%、S3/S2c 15%、HBM 裕度 10%。
4. 终胜配置必须完成：**S4 30min 长稳 + `256K` 摸顶 + Q1 完整 500 题**；任一 P0 红线命中即作废回滚 Arm A。
5. 归档：所有原始数据、指纹、日志、Q1 摘要与决策表回传 InferBench 证据仓；形成终胜配置的 `Study` / 单次实验规格，记录 `adopt/reject` 结论与回滚命令。

---

## 七、执行排期与交付物

| 阶段 | 内容 | 预计窗口（以现场为准） | 退出条件 |
| :--- | :--- | :--- | :--- |
| **P0 环境与基线** | 现场两卡初始化版对齐、镜像/权重/端口核验、6 项冒烟、R0 基线冻结（含 A1/A2 重复性、T1 基线） | 0.5 天（首次编译约 12 分钟；热启动 4–5 分钟） | Arm A 六项冒烟全过；指纹齐备；A1/A2 变异系数记录 |
| **P1 容量轮** | R1a → R1b → R2 → R3（每轮含切臂冷却、预热、S1/S2a/S2b/S3） | 0.5–1 天 | 产出并采纳/否决各轮，冻结容量配置 |
| **P2 解码与缓存轮** | R4 → R5 → R6（MTP 必带无投机金标准臂；Engram/Prefix 按资源条件执行或标 N/A） | 0.5–1 天 | 产出并采纳/否决各轮，冻结解码与缓存配置 |
| **P3 终局验证** | Q1（Arm A 与终胜各 500 题）、S4 30min 长稳 + 256K 摸顶、终局同台 PK | 1 天（Q1 单次约 0.5h 量级，实际以节点速度为准） | 终胜配置通过 P0/P1，Q1 无退化，S4 无漂移/泄漏 |
| **P4 交付** | 回填结果报告、更新本方案/实验记录、回写 Issue #69、转 InferBench Study 规格、提交证据仓 | 0.5 天 | 报告评审通过；Issue 勾选完成；Study 规格可执行 |

**交付物清单**：

1. 本方案文件（`docs/architecture/inference-optimization/1224-qwen4-35b-a3b-w4a8-ascend-2card-ab-tuning-plan-2026-12-24.md`）；
2. 结果报告（建议同目录 `1224-qwen4-35b-a3b-w4a8-ascend-2card-ab-results-2026-12-24.md`，按附录 A 模板回填全部轮次数据与终胜配置）；
3. 每臂指纹目录、原始压测数据（JSON/CSV）、日志切片与 Q1 摘要；
4. InferBench Study / 实验规格（含 S1–S4/Q1 口径、Arm 定义、门禁阈值）与证据仓归档回执；
5. Issue #69 回帖：口径确认结果、终胜配置、已知问题与后续建议（不含敏感信息）。

---

## 八、常见故障与二分定位

| 故障现象 | 根因线索 | 处置与二分定位步骤 |
| :--- | :--- | :--- |
| 启动报 `unrecognized argument: --mamba-cache-mode` | 误抄官方网页教程中的该参数（0-day 镜像未支持） | 从脚本删除 `--mamba-cache-mode align`，重启；核对只使用本文基线参数 |
| 启动失败 / `Application startup complete` 长时间不出现 | 首次编译（block sparse attention / torch.compile / 图捕获）约 12 分钟；或权重路径/权限错误；或 CANN 环境未 `source` | 查看 `server.log` 末尾；确认 `/path/to/models/Qwen4-35B-A3B-w4a8/config.json` 可读、容器挂载正确、`set_env.sh` 已加载；首次编译耐心等待 15–20 分钟；确认缓存目录挂载 |
| 重启后 HBM 不下降 / 下次启动 `Free memory` 不足 | 只 `pkill` 留孤儿 `VLLM::Worker` / `EngineCore` 占卡（参考每卡 55GB） | 按 §2.5 用带方括号的 `pkill` 清理后 `docker restart`；`npu-smi info` 核验回落到空闲基线，再启动 |
| 采样阶段 OOM / 服务在 c 高并发直接挂 | `GPU_MEM_UTIL` 过高且 `MAX_NUM_SEQS` 大（采样 `npu_top_k_top_p` 按 batch 分配临时显存）；或图捕获桶未覆盖并发 | 按安全组合回退（例如 `0.88/32` 或 `0.85/48` 实测确认）；确认 `DECODE_GRAPH_SIZES` 最大值覆盖 `MAX_NUM_SEQS`；看日志 OOM 位置二分 R2/R3 |
| 高并发吞吐上不去 / 尾延迟高 | 并发槽位不足、图捕获未覆盖、`max_num_batched_tokens` 小导致排队；或 MTP 高并发退化 | 按 R1a → R1b → R2 → R4 顺序二分；先确认 `num_requests_waiting` 是否排队，再看图捕获命中；高并发下若 MTP 反向退化，降 `MTP_TOKENS=1` 或关闭 |
| Qwen4 输出先思考再答，延迟/ token 数翻倍 | 未关闭思考模式；或用了 `preserve_thinking:false` 误以为关闭 | 所有非 Q1 请求显式加 `"chat_template_kwargs":{"enable_thinking":false}`；Q1 按协议保留 `thinking_budget=256` |
| 客户端读不到思维链 / Q1 判分异常 | 本镜像思考字段名为 `reasoning` 而非 `reasoning_content` | 在客户端/评测器做字段映射：优先读 `reasoning`，兼容 `reasoning_content`；答案取 `message.content` |
| Host RAM 飙升 / OOMKill | `ENGRAM_CPU_OFFLOAD=1` 占用约 20.5–41GB Host RAM；`/dev/shm` 或容器内存 limit 重叠 | 核对 `free -h`、容器内存 limit；R5 对照时先保证 RAM 裕度；必要时关闭卸载回退 `ENGRAM_CPU_OFFLOAD=0`（注意 HBM 会上升），或调整宿主资源 |
| 更换容器后首次启动极慢或缓存丢失 | `/root/.cache/vllm` 在容器可写层，重建即丢 | 启动容器时挂载宿主机缓存目录；将缓存丢失视为重建成本，不计入服务指标 |
| 256K 上下文请求失败/TTFT 极长/OOM | 两卡 KV 池容量不足（参考 8 卡 1M 配置 KV 池约 3.0M tokens，两卡按显存同比缩小） | 先看启动日志 `NPU KV cache size`；按 S2c 摸顶记录最大稳定上下文；必要时将 `MAX_MODEL_LEN` 回调至 131072 或降低并发，不要强行 1M |
| 修改 `MTP_METHOD` 后启动报配置校验失败 | 仅更换镜像 tag 时可能出现（当前镜像已确认 `qwen4_exp_mtp` 可用） | `docker exec ... vllm serve --help \| grep -i speculative` 或在镜像内检索 parser 名称；统一确认后写入指纹与文档 |
| 切臂后结果异常漂移 | 未冷重启（Prefix Cache/图捕获/编译缓存残留）、其他占卡任务、时钟/温度漂移 | 严格按 §3.2 停机冷却 + 指纹断言；检查 `npu-smi` 是否有其他进程；采用 ABBA 与 A 端点夹测检验漂移 |

---

## 附录 A：结果记录模板

### A.1 每臂元数据（`meta.json` 建议字段）

```json
{
  "arm": "R4_mtp1",
  "round": "R4",
  "timestamp": "2026-12-24T15:00:00+08:00",
  "node_role": "single-node-abba",
  "image_digest": "sha256:...",
  "weight": {"repo": "Eco-Tech/Qwen4-35B-A3B-w4a8", "quantization": "ascend", "dtype": "bfloat16", "shards": 14, "tensor_gb": 48.9, "config_sha256": "..."},
  "model_env_sha256": "...",
  "start_script_sha256": "...",
  "params": {
    "TP_SIZE": 2, "DP_SIZE": 1, "USE_EP": 1,
    "MAX_MODEL_LEN": 262144, "MAX_NUM_SEQS": 32, "MAX_NUM_BATCHED_TOKENS": 4096,
    "GPU_MEM_UTIL": 0.88, "USE_MTP": 1, "MTP_TOKENS": 1,
    "ENGRAM_CPU_OFFLOAD": 1, "ENABLE_PREFIX_CACHING": 1,
    "DECODE_GRAPH_SIZES": "1,2,4,8,16,32"
  },
  "startup": {"cold_start_sec": 0, "kv_cache_tokens": 0},
  "idle_hbm_mib_per_card": [0, 0]
}
```

### A.2 性能数据表（每行一个测量点，CSV/JSON 同构）

| 字段 | 说明 |
| :--- | :--- |
| `arm` / `round` / `suite` | 臂名、轮次、套件（S1/S2a/S2b/S2c/S2d/S3/S4） |
| `concurrency` | 并发 C |
| `input_len` / `output_len` | 输入/输出长度（tokens） |
| `requests` / `errors` / `retracted` | 请求数/错误数/驱逐数 |
| `ttft_p50_ms` / `ttft_p95_ms` | 首 token 延迟 |
| `tpot_p50_ms` / `tpot_p95_ms` | 每输出 token 延迟 |
| `output_tok_per_s` / `req_per_s` | 输出吞吐 / 请求吞吐 |
| `hbm_peak_pct` / `hbm_peak_mib` | 每卡 HBM 峰值（百分比与 MiB，取最大卡） |
| `aicore_util_pct` | AICore 平均利用率（T1 采样） |
| `spec_accept_rate` | MTP 接受率（仅 MTP 臂） |
| `prefix_hit_rate` | 前缀命中率（仅 S2d/R6 相关） |
| `notes` | 日志异常、预热说明、环境差异 |

### A.3 轮次决策记录（每轮一行）

| 轮次 | Arm B 变量 | P0 是否全过 | 关键指标相对 Arm A | 决策（采纳/否决） | 原因与回滚动作 |
| :---: | :--- | :---: | :--- | :---: | :--- |
| R0 | 无（A1/A2） |  |  | 基线冻结 |  |
| R1a | `MAX_NUM_SEQS` |  |  |  |  |
| R1b | `DECODE_GRAPH_SIZES` |  |  |  |  |
| R2 | `MAX_NUM_BATCHED_TOKENS` |  |  |  |  |
| R3 | `GPU_MEM_UTIL` |  |  |  |  |
| R4 | `USE_MTP/MTP_TOKENS` |  |  |  |  |
| R5 | `ENGRAM_CPU_OFFLOAD` |  |  |  |  |
| R6 | `ENABLE_PREFIX_CACHING` |  |  |  |  |

### A.4 Q1 结果摘要（Arm A 与终胜各一份）

| 指标 | Arm A | 终胜配置 | 外部锚点 `intel-500-qwen4-omlx-20261222` |
| :--- | ---: | ---: | ---: |
| 通过率 |  |  | 91.2%（456/500） |
| HTTP 正常数 |  |  | 500/500 |
| 截断 / 空答 / `</think>` 泄漏 / U+FFFD |  |  | 0 / 0 / 0 / 0 |
| 平均 completion tokens / 总耗时 |  |  | 324.49 / 1454.79s |
| 维度 breakdown |  |  | 见 `intel-baseline.md` |
| 工具调用/并行调用格式 |  |  | 参考文章 24 次样本（仅趋势） |

---

## 附录 B：开工前现场确认清单

- [ ] 现场两卡初始化版本的 `model.env`、`start_vllm.sh`、容器启动命令与本文 §2.2 方案 A（对照 §2.3 方案 B）的逐项 diff（特别核对 `PORT`、`MAX_MODEL_LEN`、`MAX_NUM_SEQS`、`MAX_NUM_BATCHED_TOKENS`、`GPU_MEM_UTIL`、`ENGRAM_CPU_OFFLOAD`、`DECODE_GRAPH_SIZES`；`MTP_METHOD` 已确认 `qwen4_exp_mtp`，仍核对与现场一致）；
- [ ] 权重确认：目录为 `Eco-Tech/Qwen4-35B-A3B-w4a8`（非 `-mxfp`、非 BF16），`config.json` 量化标识为 `ascend`，14 分片、48.9 GB tensor（`du` 约 46 GB），`/v1/models` 回显 `qwen4-35b-a3b`；
- [ ] 实测硬件/软件基线：`npu-smi info`（卡数、型号、HBM、Health、空闲 HBM）、`free -h`、`df -h /dev/shm`、CANN/HDK/镜像 `RepoDigest`、权重落盘体积与分片数；
- [ ] 目标场景与 SLA：交互优先还是吞吐优先、目标并发档、TTFT/TPOT 初始阈值（R0 后回填 P1 表）；
- [ ] 是否有第二台同构 2 卡节点（决定双机同窗 vs 单机 ABBA）；
- [ ] 是否允许长上下文（256K）压测与 30 分钟长稳窗口；
- [ ] Q1 500 题在目标节点上的预计耗时是否可接受（若过慢，明确“R0 与终胜各跑 1 次全量，中间轮回只跑定向功能探针”）；
- [ ] 宿主机 RAM 是否满足 `ENGRAM_CPU_OFFLOAD=0/1` 对照条件（不满足则 R5 中 `0` 标 N/A）；
- [ ] 证据归档路径与 InferBench 节点纳管信息（不写敏感值，仅记录节点 ID）。

---

## 参考资料

- `docs/architecture/inference-optimization/1223-deepseek-v4.1-flash-1214-bw1100-deployment-plan-2026-12-23.md`（A/B 调优与门禁范本，S1–S4/Q1/T1 口径来源）
- `docs/architecture/inference-optimization/1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md`（AB 实验总纲与套件定义）
- `docs/architecture/inference-optimization/intel-baseline.md`（Qwen4 500 题统一智力测试基线与评测协议）
- `docs/architecture/multi-arm-ab-study-platform-design.md`（多臂 A/B/N 对照实验规范与护栏口径）
- `docs/architecture/inference-optimization/1223-deepseek-v4.1-flash-1214-bw1100-materials-checklist-2026-12-24.md`（物料与交付清单）
- 参考文章《昇腾环境落地 Qwen4-35B-A3B，部署文档 + 生产调优来了！》（W4A8 启动参数、环境变量、8×910B3 实测基线与 W4A8 vs BF16 对照；两卡参数在此基础上按 `05_昇腾910B_双机16卡_Qwen4-35B-A3B与小模型_第四范式K8s部署方案` 的 A2 两卡稳态基线收敛）
- vLLM-Ascend 官方文档《Qwen4-35B-A3B（实验性支持）》（A2/A3 权重版本表：`w4a8` 对应 A2/A3、`w4a8-mxfp` 仅 950DT；A2 单节点 TP2×DP1 启动参数与环境变量）
- 仓库内昇腾采集与拓扑识别：`inferbench/adapters/collectors/ascend.py`、`inferbench/adapters/collectors/inference_discovery.py`
