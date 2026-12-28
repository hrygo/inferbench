# DeepSeek-V4.1-Flash-1214 海光 8×BW1100 部署方案与资源清单

> **版本**：正式发布版（`v3.2`）｜ **生效日期**：2026-12-24
> **目标模型**：`hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram`（ModelScope，2026-12-23 更新）
> **目标架构**：`sglang-router`（`--policy cache_aware --dp-aware`）+ 海光 **8 × BW1100** 单机 `TP8·DP8·EP8`（`sglang-das 0.5.18-sf_b075` + `DeepEP` + `DeepGEMM` + `DSPARK` + `Engram Host Table` + Radix Cache）
> **实施路径**：**阶段一**（1 台专属 8 卡机 + `sglang-router` 一步到位跑通与验收）→ **阶段二**（2 台专属 8 卡机同态双机 A/B 调优定版，终局双机合池挂载同一 `sglang-router`）

---

## 一、所需资源与物料清单

物料获取遵循两项原则：**服务器上已存在的资产直接复用，不重复下载或拷入**；缺失项严格以 **10 GB** 为界——大于 10 GB 或内网受限大件由海光交付，10 GB 及以下全部由自研侧自行准备。

### 1.1 算力与路由层资源规格

对齐 `ard-dedicated` 池现网 8 卡实例配额（`topologies.json` 中 `glm5.3-flash-1223`）及集群已验证的 `sglang-router` 规格：

| 组件 / 阶段 | 数量 | 资源规格要求 | 关键约束说明 |
| :--- | :---: | :--- | :--- |
| **Worker · 阶段一** | 1 台专属机 | `dcu-bw1100:8`（`gfx938`）、`CPU ≥ 128C`、`RAM ≥ 512Gi`（建议 `768Gi`）、`SHM ≥ 64Gi`、开启 **2 MiB 透明大页（THP）**、数据盘可用 `≥ 1TB` | `per_rank` 模式下 Engram 表驻留匿名主机内存（依赖 2 MiB THP），**不占用 `/dev/shm`**；`768Gi` RAM 可留足权重加载期 Page Cache 裕度 |
| **Worker · 阶段二** | 2 台同构专属机 | 同上，且两台机驱动、固件、DTK、THP、镜像与权重完全一致 | Node A 冻结阶段一基线（Arm A），Node B 执行单变量调优（Arm B） |
| **`sglang-router`（阶段一即引入）** | 阶段一单机 1 实例；双机合池推荐 `1 Active + 1 Standby`（若双活 2 副本，前置网关必须按 `X-Session-Id` 做一致性哈希） | CPU `2C–4C`、`RAM 4Gi–8Gi`（K8s 下配 `dns-worker-sync` Sidecar `250m / 256Mi`） | 阶段一单机同宿主机容器运行；K8s 编排基于 `specs/1222/sgl-router/k8s-sgl-router.yaml` 派生 `k8s-sgl-router-1214-dp8.yaml` |

### 1.2 服务器存量复用清单（只核验，不重复下载/拷入）

| 编号 | 存量资产 | 现网核验依据 | 操作要求 |
| :---: | :--- | :--- | :--- |
| **E1** | **宿主机驱动 / DTK / `hyhal`** | `ard-dedicated` 池 BW1100 节点已就绪 `dtk26041` 运行环境与 `/opt/hyhal`、`/usr/local/hyhal` | 仅只读核验卡型为 `gfx938` 且驱动满足 `sf_b075` 要求，不重装（仅新机版本偏低时通知海光升级） |
| **E2** | **`sglang-router` 镜像与编排脚本** | 集群已验证通过 `sgl-router` 镜像、`k8s-sgl-router.yaml` 与免 RBAC `dns_worker_sync.py` | 直接复用现有镜像，不重复拉取；K8s 清单按 §2.5 规格派生 `dp8ep8-1214` 版本 |
| **E3** | **InferBench 压测资产与题库** | 仓库及控制机已存 `intel-question-bank-500` 与 `1222` 对称压测套件 | 直接复用，不重复下载 |

### 1.3 海光侧交付清单（仅 `> 10 GB` 大件或内网受限资产）

| 编号 | 交付项 | 预估体量 | 精确标识与规格 | 交付要求 |
| :---: | :--- | :---: | :--- | :--- |
| **H1** | **推理容器镜像（内置 `sglang-das`）** | ~20–40 GB（内网大件） | `10.16.1.152:5000/jenkins/model_test_env/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4`（或海光更新版 `1214` 专用镜像，内置 `/home/sglang/sglang-das/python`） | 先查 `docker images --digests`，存在同 Digest 直接复用；缺失时由海光导入本机或提供拉取凭证（**严禁使用现网 `1221b` 基础 `0.5.18-dtk26041` 镜像**） |
| **H2** | **模型权重主体（`1214` 专属）** | 数百 GB（`engram` 同步 INT4 量化，体积小于 FP8-Engram 版的 461 GB 与 Ascend W4A8 版的 529 GB，以落盘 `du -sh` 实测为准） | `hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram` 完整目录（HG-235 存量 `1017-FP8` 718.41 GiB 为旧版，不可混用） | 先查 `/models_local` 与 `/data/models`，同版且分片完整直接复用；缺失且无外网带宽时由海光拷入 `/models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram` |
| **H3** | **书面参数确认** | 文本 | ① 镜像已合入 `1214-INT4-w4a8-engram`、Radix Cache（Rust `TreeCore` 或 Python 回退）及 DSPARK 并发校验修复（上游 `#34189`）；② 单机 8 卡 `deepep` 所需 `ROCSHMEM_*` 与 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 建议值（确认是否保持 `NCCL_IB_DISABLE=1`）；③ 是否需 8 卡专用 `deepep_IntraConfig.json`（及对应 CLI 参数）或额外宿主机挂载（如 `/public`） | 文本反馈即可；若需专用 `deepep_IntraConfig.json`（数 KB），提供文件由自研侧落盘 |

### 1.4 自研侧准备清单（`≤ 10 GB`，存量存在即跳过）

| 编号 | 物料 | 预估体量 | 获取与复用方式 |
| :---: | :--- | :---: | :--- |
| **D1** | **`sglang-das` 补丁代码（按需）** | 数十 MB | 先检查镜像内 `/home/sglang/sglang-das/python`；已内置直接复用，仅分离时自行拉取 |
| **D2** | **DeepEP 拓扑配置 `deepep_IntraConfig.json`** | 数 KB | 先查 `/models_local/*/ep_config.json` 与 `/data/configs/`；若海光 H3 提供新 JSON，直接落盘 |
| **D3** | **模型元信息核验文件** | `< 10 MB` | 直接下载 `config.json`、`README.md`、`model.safetensors.index.json` 用于分片完整性核验 |
| **D4** | **评测工具 `evalscope` 及题库缓存** | 数百 MB | 先在容器内核验 `python3 -c "import evalscope"`；已装直接复用，缺失由自研侧在线安装或上传离线 `wheelhouse` |
| **D5** | **启动脚本与 DP8 门禁脚本** | 数 KB | 编写 Worker/Router 启动脚本，并基于 `specs/1222/gate0_and_preflight_1222.py` 派生 `gate0_and_preflight_1223.py`（适配 `--dp-size 8`、`--model deepseek-v4.1-flash-1214` 与 DP8 臂指纹断言） |

---

## 二、阶段一：单机 8×BW1100 + `sglang-router` 部署与验收

### 2.1 部署前存量、硬件与端口核验

执行前先核验硬件、透明大页、端口空闲状态以及存量镜像/权重，避免重复传输与端口冲突：

```bash
# 1. 核验 8 卡设备、卡型（需 gfx938）、内存、2 MiB THP 与磁盘空间
ls -l /dev/kfd /dev/dri/
hy-smi || rocm-smi
rocminfo 2>/dev/null | grep -E 'Name:|gfx' | head -n 10 || true
free -h
cat /sys/kernel/mm/transparent_hugepage/enabled   # 期望 [always] 或 [madvise]
for d in /models_local /data /dev/shm; do [ -d "$d" ] && df -h "$d"; done
ls -ld /opt/hyhal /usr/local/hyhal 2>/dev/null || true
ls -l /data/configs/deepep_IntraConfig.json 2>/dev/null || true

# 2. 核验端口空闲（现网 glm5.3-flash-1223 亦使用 8000，须确认 8000/8001/29000 无冲突）
ss -lntp | grep -E ':8000|:8001|:29000' || echo "OK: 8000/8001/29000 空闲"

# 3. 核验镜像存量（存在 sf_b075/dpskv4 镜像则跳过 H1；1221b 基础 0.5.18 镜像不支持 deepseek_v41）
docker images --digests | grep -E 'sglang|sgl-router|dpskv4|sf_b075' || true

# 4. 核验权重存量（同版且分片齐全则跳过 H2 与 §2.2）
find /models_local /data -maxdepth 3 -iname '*DeepSeek-V4.1*1214*' 2>/dev/null || true
```

### 2.2 权重获取与完整性核验（备选回退路径）

常规路径由海光按 **H2** 落盘；仅当服务器可直连 ModelScope 且需自行拉取时执行，并统一执行分片零缺失核验：

```bash
export MODEL_DIR=/models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram
if [ -f "$MODEL_DIR/model.safetensors.index.json" ]; then
  echo "SKIP: $MODEL_DIR 已存在，直接执行分片核验"
else
  mkdir -p "$MODEL_DIR"
  python3 -c "
from modelscope import snapshot_download
print(snapshot_download(
    'hygon/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram',
    local_dir='$MODEL_DIR',
))
"
fi

# 核验实际落盘体积与索引分片完整性
du -sh "$MODEL_DIR"
python3 -c "
import json, os
idx = json.load(open('$MODEL_DIR/model.safetensors.index.json'))
files = sorted(set(idx['weight_map'].values()))
missing = [f for f in files if not os.path.isfile(os.path.join('$MODEL_DIR', f))]
print(f'shards={len(files)}, missing={len(missing)}')
assert not missing, f'Missing shards: {missing[:5]}'
"
```

### 2.3 启动 Worker 容器

容器通过 `--ipc=host` 直接复用宿主机 `/dev/shm`（不叠加互斥的 `--shm-size` 参数）；启动前已由 §2.1 确认宿主机 `/dev/shm ≥ 64Gi`：

```bash
export MODEL_DIR=/models_local/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram
export WORKER_IMAGE="10.16.1.152:5000/jenkins/model_test_env/sglang:0.5.18-ubuntu22.04-dtk26041-py3.10-sf_b075-20261112-1442-dpskv4"
test -d "$MODEL_DIR" || { echo "ERROR: MODEL_DIR 不存在"; exit 1; }

EXTRA_MOUNTS=()
[ -d /usr/local/hyhal ] && EXTRA_MOUNTS+=(-v /usr/local/hyhal:/usr/local/hyhal:ro)
[ -d /opt/hyhal ] && EXTRA_MOUNTS+=(-v /opt/hyhal:/opt/hyhal:ro)
[ -f /data/configs/deepep_IntraConfig.json ] && EXTRA_MOUNTS+=(-v /data/configs/deepep_IntraConfig.json:/etc/sglang/deepep_IntraConfig.json:ro)

docker run -d --name dsv41-1214-worker \
  --privileged \
  --device=/dev/kfd \
  --device=/dev/dri \
  --cap-add=SYS_PTRACE \
  --security-opt seccomp=unconfined \
  --ulimit memlock=-1:-1 \
  --ipc=host \
  --network host \
  "${EXTRA_MOUNTS[@]}" \
  -v "$MODEL_DIR:/models/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram:ro" \
  "$WORKER_IMAGE" sleep infinity
```

> 若海光 H3 确认需挂载 `/public` 依赖目录，追加 `-v /public:/public:ro` 即可。

### 2.4 启动 SGLang Worker（容器内标准基线脚本）

单机与 `sglang-router` 同宿主机部署时，Worker 监听内部端口 **`8001`**，对外统一由 `sglang-router` 监听 **`8000`**（K8s 独立 Pod 部署时 Worker 与 Router 均可监听 `8000`）。因前置 `sglang-router --policy cache_aware --dp-aware`，生产基线默认开启 Radix Cache，**严禁追加 `--disable-radix-cache`**（仅允许在排查精度/吞吐隔离对照时临时启用）。

```bash
#!/usr/bin/env bash
set -euo pipefail

# --- 运行时、离线保护与长连接保活 ---
export PYTHONPATH="/home/sglang/sglang-das/python${PYTHONPATH:+:$PYTHONPATH}"
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_TIMEOUT_KEEP_ALIVE=900

# --- 单机 8 卡 rocSHMEM / DeepEP 通信参数（按 H3 书面确认值配置）---
export ROCSHMEM_DISABLE_HDP_FLUSH=1
export ROCSHMEM_HEAP_SIZE=3173741824
export ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288
# 须满足 >= max(最坏单 rank prefill chunk, 最大 verify batch)；8192/8=1024 为零裕度，默认 2048，16384 分块时设为 4096
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK:-2048}

# --- 关闭与 V4.1 W4A8 冲突的旧算子路径（严禁开启 AITER_MOE）---
export SGLANG_OPT_SWIGLU_CLAMP_FUSION=false
export SGLANG_USE_AITER=0
export SGLANG_USE_AITER_AG=0
export SGLANG_ROCM_USE_AITER_MOE=0
export SGLANG_KVALLOC_KERNEL=0
export HSA_USERPTR_FOR_PAGED_MEM=0

# --- Engram Host Table 卸载（锁定 sglang-das 0.5.18 栈；升级上游 >=1.0 须移除并改用 --engram-config '{"placement":"cpu"}'）---
export SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE=1
export SGLANG_DSV41_ENGRAM_HOST_TABLE_LAYOUT=per_rank
export SGLANG_HCU_ENABLE_DSV41_W4A8_ENGRAM_LOAD_OPTIMIZATION=1
export SGLANG_HCU_OPT_ENGRAM_GATE=1

# --- HCU LightOp / MLA / W4A8 融合算子 ---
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
export SGLANG_USE_W4A8_MASKED_HIPC=1
export SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1

# --- 服务参数（全量参数化，支持阶段二 R1–R4 直接注入环境变量复跑）---
readonly PORT=${PORT:-8001}
readonly MODEL_PATH=${MODEL_PATH:-/models/DeepSeek-V4.1-Flash-1214-Channel-INT4-w4a8-engram}
readonly SERVED_NAME=${SERVED_NAME:-deepseek-v4.1-flash-1214}
readonly CONTEXT_LENGTH=${CONTEXT_LENGTH:-262144}
readonly CHUNKED_PREFILL_SIZE=${CHUNKED_PREFILL_SIZE:-8192}
readonly MEM_FRACTION_STATIC=${MEM_FRACTION_STATIC:-0.89}
readonly CPU_OFFLOAD_GB=${CPU_OFFLOAD_GB:-0}
readonly DIST_TIMEOUT=${DIST_TIMEOUT:-1800}
readonly WATCHDOG_TIMEOUT=${WATCHDOG_TIMEOUT:-600}
readonly MAX_RUNNING_REQUESTS=${MAX_RUNNING_REQUESTS:-64}
readonly CUDA_GRAPH_MAX_BS_DECODE=${CUDA_GRAPH_MAX_BS_DECODE:-64}
readonly DSPARK_ENABLED=${DSPARK_ENABLED:-1}
readonly DSPARK_BLOCK_SIZE=${DSPARK_BLOCK_SIZE:-5}
readonly ENABLE_PARSERS=${ENABLE_PARSERS:-0}

SPEC_ARGS=()
if [ "$DSPARK_ENABLED" = "1" ]; then
  SPEC_ARGS=(
    --speculative-algorithm DSPARK
    --speculative-dspark-block-size "$DSPARK_BLOCK_SIZE"
    --speculative-moe-a2a-backend deepep
    --speculative-moe-runner-backend deep_gemm
  )
fi

PARSER_ARGS=()
if [ "$ENABLE_PARSERS" = "1" ]; then
  # 如旧分支不识别 auto，按 §2.6.3 枚举命令替换为确切解析器名称
  PARSER_ARGS=(--reasoning-parser auto --tool-call-parser auto)
fi

# 若 H3 确认需显式传入 deepep_IntraConfig.json，在此追加对应 CLI 参数（如 --deepep-config /etc/sglang/deepep_IntraConfig.json）
exec sglang serve \
  --model-path "$MODEL_PATH" \
  --served-model-name "$SERVED_NAME" \
  --model-loader-extra-config '{"enable_multithread_load": true,"num_threads": 64}' \
  --tp-size 8 \
  --dp-size 8 \
  --ep-size 8 \
  --enable-dp-attention \
  --enable-dp-lm-head \
  --host 0.0.0.0 \
  --port "$PORT" \
  --trust-remote-code \
  --context-length "$CONTEXT_LENGTH" \
  --chunked-prefill-size "$CHUNKED_PREFILL_SIZE" \
  --mem-fraction-static "$MEM_FRACTION_STATIC" \
  --cpu-offload-gb "$CPU_OFFLOAD_GB" \
  --dist-timeout "$DIST_TIMEOUT" \
  --watchdog-timeout "$WATCHDOG_TIMEOUT" \
  --max-running-requests "$MAX_RUNNING_REQUESTS" \
  --cuda-graph-backend-prefill disabled \
  --cuda-graph-max-bs-decode "$CUDA_GRAPH_MAX_BS_DECODE" \
  --moe-runner-backend deep_gemm \
  --moe-a2a-backend deepep \
  --deepep-mode auto \
  "${SPEC_ARGS[@]}" \
  --enable-metrics \
  --enable-cache-report \
  "${PARSER_ARGS[@]}"
```

> **运行约束**：① `DSPARK` 开启时不支持请求级 `"return_logprob": true`，评测任务禁止开启 logprob；② `MEM_FRACTION_STATIC=0.89` 留出 `11%` 静态外 HBM 给 `ROCSHMEM_HEAP_SIZE`（3 GiB/rank）、激活与 262K 工作区，若图捕获 OOM 直接以 `MEM_FRACTION_STATIC=0.85` 重拉；③ 若启动日志提示缺失 Rust `TreeCore` 扩展，追加 `SGLANG_UNIFIED_RADIX_TREE_CORE_BACKEND=python` 并反馈海光；④ 启动日志须核验 `2 MiB THP` 覆盖率与实际生效的 `kv_cache_dtype`。

### 2.5 启动 `sglang-router`（阶段一即默认前置）

- **单机 Docker 模式**（复用现网 `sgl-router` 镜像与默认平衡档 `R_DEF`：`0.5 / 4 / 1.5`，对外暴露 `8000`；`--worker-urls` 必须携带 `http://` 协议头）：
  ```bash
  export ROUTER_IMAGE="<填写 §2.1 核验通过的现网 sgl-router 镜像名:tag>"
  test -n "$ROUTER_IMAGE" || { echo "ERROR: 未指定 ROUTER_IMAGE"; exit 1; }

  docker run -d --name dsv41-1214-router \
    --restart unless-stopped \
    --network host \
    --cpus 4 --memory 8g \
    "$ROUTER_IMAGE" \
    --host 0.0.0.0 \
    --port 8000 \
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
  ```
- **K8s 编排模式（智算平台免 RBAC）**：基于 `specs/1222/sgl-router/k8s-sgl-router.yaml` 与 `dns_worker_sync.py` 派生独立清单 `k8s-sgl-router-1214-dp8.yaml`，终态规格如下：
  1. **共享内存卷**：`volumes.dshm.emptyDir.sizeLimit: 64Gi`（`per_rank` 模式下 Engram 不占 `/dev/shm`，且 memory-backed `emptyDir` 计入 Pod `memory` cgroup 配额，避免过大挤压主机内存）；
  2. **Worker 资源配额**：`dcu-bw1100: 8`、`cpu: 128`、`memory: 640Gi`（节点支持时建议 `768Gi`；若集群硬配额为 `512Gi`，须同步监控 `dshm` 与加载期 Page Cache 峰值）；
  3. **路由池与服务发现**：标签 `routing-pool: dp8ep8-1214`，Headless Service 指向本模型 Worker Pod 端口；
  4. **Router 副本策略**：阶段一 `replicas: 1`；阶段二双机合池采用 `1 Active + 1 Standby`，若启用 `replicas: 2` 双活则前置网关必须配置基于 `X-Session-Id` 的一致性哈希（防止多副本前缀树分裂）；
  5. **Sidecar 地址格式**：`dns-worker-sync` 目标服务名与 `--worker-urls` 保持 `http://<pod-ip>:<port>`；
  6. **Worker 启动参数**：注入 §2.4 完整环境变量及 `--context-length 262144 --chunked-prefill-size 8192`。

### 2.6 阶段一四步验收与基线冻结（全部经 `sglang-router` 8000 端口）

1. **路由闭环、冷热一致性与对话冒烟**：
   - 检查 Router `GET http://127.0.0.1:8000/readiness` 与 Worker `GET http://127.0.0.1:8001/get_server_info`，确认 `tp_size=8 / dp_size=8 / ep_size=8 / context_length=262144 / chunked_prefill_size=8192 / kv_cache_dtype / DSPARK`。
   - 执行 `gate0_and_preflight_1223.py`（`--dp-size 8 --model deepseek-v4.1-flash-1214`），核验零 `DPRoutingUnavailable`；经 `8000` 端口连发 2 次相同长前缀请求（`temperature=0`），验证第 2 次缓存命中率 `≥ 50%`、冷/热输出完全一致且 `DP0..DP7` `cached_tokens` 分布正常。
   - 连发 5 轮中英文/代码对话及并发异构长短标识符复述探针（排查 DSPARK `#34189` 单字符篡改风险），确认无重复、无 `U+FFFD` 乱码、无空输出。
2. **三项精度复测（经 Router `8000` 端口执行 `evalscope`）**：
   DeepSeek-V4.1-Flash-1214 为思考链模型（`reasoning_content` 与最终答案共享 `max_tokens` 预算），正式复测统一使用 `temperature=1.0, top_p=0.95` 与充裕输出预算，并在报告中强制核验 `finish_reason == "length"` 截断率；若任一分项较海光基线回退 `≥ 2pp`，追加一组直连 `8001`（临时 `--disable-radix-cache`）对照以隔离路由与缓存因素：
   ```bash
   # 1) gsm8k（海光参考基线 98%）
   evalscope eval \
     --model deepseek-v4.1-flash-1214 \
     --api-url http://127.0.0.1:8000/v1 \
     --api-key EMPTY \
     --eval-type service \
     --datasets gsm8k \
     --limit 100 \
     --eval-batch-size 8 \
     --generation-config '{"temperature": 1.0, "top_p": 0.95, "max_tokens": 16384}'

   # 2) humaneval（海光参考基线 99%）
   evalscope eval \
     --model deepseek-v4.1-flash-1214 \
     --api-url http://127.0.0.1:8000/v1 \
     --api-key EMPTY \
     --eval-type service \
     --datasets humaneval \
     --limit 100 \
     --eval-batch-size 8 \
     --generation-config '{"temperature": 1.0, "top_p": 0.95, "max_tokens": 16384}'

   # 3) math_500 Level 3（海光参考基线 98%）
   evalscope eval \
     --model deepseek-v4.1-flash-1214 \
     --api-url http://127.0.0.1:8000/v1 \
     --api-key EMPTY \
     --eval-type service \
     --datasets math_500 \
     --dataset-args '{"math_500": {"subset_list": ["Level 3"]}}' \
     --eval-batch-size 8 \
     --generation-config '{"temperature": 1.0, "top_p": 0.95, "max_tokens": 32768}'
   ```
3. **推理与工具调用 Parser 回归（需重启 Worker 进程）**：
   - 以 `ENABLE_PARSERS=1` 重启 §2.4 脚本（等价追加 `--reasoning-parser auto --tool-call-parser auto`；如旧分支不识别 `auto`，在容器内执行 `python3 -c "from sglang.srt.function_call.function_call_parser import FunctionCallParser; print(list(FunctionCallParser.ToolCallParserEnum.keys()))"` 获取确切名称）。
   - 经 Router `8000` 端口验证 `reasoning_content` 无 `</think>` 泄漏、原生并行 `tool_calls` 与强制 `tool_choice` 正常返回（核查 `HYGON-AI/sglang-das#721`）。
4. **基线冻结**：归档 Worker 与 Router 镜像 `RepoDigest`、`sglang-das` commit、**含 `ENABLE_PARSERS=1` 的最终启动脚本与参数快照**、8 卡 HBM/主机 `MemAvailable`/`Mlocked`/`/dev/shm` 峰值、2 MiB THP 覆盖率日志、`finish_reason == "length"` 截断率及精度报告，作为阶段二 Arm A 冻结基线。

---

## 三、阶段二：双机 8×BW1100 A/B 调优与合池上线

### 3.1 双机角色与切臂规程

- **Node A（Arm A）**：全程锁死阶段一冻结的 **Worker + `sglang-router`** 基线不动。
- **Node B（Arm B）**：同构运行 **Worker + `sglang-router`**，每轮严格只变更 1 个正交变量；每次切臂同步重建 Worker 与 Router 容器（清空近似前缀树）→ 冷却 30s → 核验残余显存 `< 1%` → 执行 `gate0_and_preflight_1223.py` 指纹断言 → 与 Node A 同窗背靠背执行测试套件。

### 3.2 六轮递进调优队列（严格单变量正交控制）

| 轮次 | 实验主题 | Arm B 唯一改动变量（相对 Arm A 基线） | 观测指标与执行约束 |
| :---: | :--- | :--- | :--- |
| **R1** | **DSPARK 步长收敛** | `DSPARK_BLOCK_SIZE`：`5` → `3` → `2` → `DSPARK_ENABLED=0` | `S2b` 热 `TPOT P50/P95`、8-Rank 接受率极差、`wall TPS`；每次切步长会使 DeepGEMM JIT 形状缓存失效，须预留冷预热时间，并在 `C=32/64` 高并发下复核投机正收益 |
| **R2** | **Router 平衡阈值精调** | 三档完整参数元组：`R_DEF`（`0.5 / 4 / 1.5`）vs `R_LONG`（`0.3 / 6 / 2.0`）vs `R_SPREAD`（`0.6 / 2 / 1.25`） | `S2d` 共享 6K System Prompt 8-Rank 均衡度、`105K` 零乒乓、`S3` 短请求防饿死 |
| **R3a** | **最大并发上限寻优** | 固定 `CUDA_GRAPH_MAX_BS_DECODE=64`，单变量扫 `MAX_RUNNING_REQUESTS`：`64` vs `32` vs `96` | `S1` 满载 Goodput、`S2b` 尾延迟、HBM 峰值（未显式设置时 DSPARK 默认重置为 48） |
| **R3b** | **Decode Graph 桶上限寻优** | 固定 R3a 胜出并发值，单变量扫 `CUDA_GRAPH_MAX_BS_DECODE`：`64` vs `32` vs `96` | `S2b` Decode 尾延迟、静态图捕获显存开销 |
| **R4** | **Prefill 分块与显存比例** | 先测 `CHUNKED_PREFILL_SIZE`（`8192` vs `16384`，同步调 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=4096`），再测 `MEM_FRACTION_STATIC`（`0.89` vs `0.85`） | `S2a` 冷 `TTFT`、`S2b` 热 `TPOT P95`、`num_retracted_reqs` |
| **R5** | **HCU 融合算子精调** | 单项验证 `LIGHTOP_PREFILL_SPARSE_PREP_FUSION`（`3` vs `0`）、`SGLANG_DSV4_HC_BF16X3_MIN_ROWS`（`4096` vs `2048`）、`SGLANG_HCU_FUSED_MHC_BOUNDARY`（`1` vs `0`） | `TTFT`、`TPOT`、`Q1` 数值一致性 |
| **R6** | **（可选）1214 FP8 横向对照** | 待 `HYGON-AI/inference-cookbook-das` **PR #808 / PR #834** 合入并获取配套镜像后同台 PK | 三项精度、`S1`/`S2b` 吞吐上限、显存裕度 |

### 3.3 双机合池长稳验收与归档

终胜配置收敛后，将两台专属 8 卡机（共 16 卡）统一接入同一 **`sglang-router`（`--policy cache_aware --dp-aware`）+ Headless DNS Sidecar** 池（推荐 `1 Active + 1 Standby`；若启用 2 副本双活，前置网关必须按 `X-Session-Id` 做一致性哈希，严禁无粘性轮询导致前缀树分裂），执行 **30 分钟长稳压测（`S4`）+ `180K` 摸顶 + 双机弹性摘除/恢复演练**；全部遥测与验收证据回传 **InferBench 证据仓**，通过 `/tuning` 台账执行 `adopt_experiment` 封版上线。

---

## 附录 A：版本选型与架构核验

### A.1 版本横向对比（`var/20261223.zip` 实测 + 公开调研）

| 对比维度 | 现网 `V4-Flash-0731`（`topologies.json`） | `V4.1-Flash-1017-FP8`（`20261223.zip` 实测） | **`V4.1-Flash-1214-INT4-w4a8-engram`（目标版本）** |
| :--- | :--- | :--- | :--- |
| **模型架构** | 上一代 284B MoE（13B 激活） | `DeepseekV41ForCausalLM`（~763B：552B MoE + 196.6B Engram；8B prefill / 16B decode） | 同构 763B 架构，**新增原生并行 Tool Calling**（多步 Agent 耗时降低 40%–60%） |
| **KV 缓存开销** | ~3,560 B/token | ~890 B/token（仅 `kv_source_layer_ids=[2,8,14,20]` 4 层写入共享 latent） | ~890 B/token（同等 4× KV 压缩优势） |
| **权重体积与 Engram** | 适配 4 卡 `dcu-bw1100:4` | 实测 **718.41 GiB**（48 分片、96,087 张量），其中 `00047`/`00048` 两张 FP8 `engram` 表占 **~196.6 GB** | 权重与 **Engram 同步 INT4 量化**（体积小于 FP8-Engram 版的 461 GB 与 Ascend W4A8 版的 529 GB，以落盘 `du -sh` 实测为准），支持 **Engram Host Table 卸载至主机内存** |
| **镜像与兼容现状** | `sglang:0.5.18-dtk26041` 现网运行 | 公开 `0.5.18` 报 `model type deepseek_v41` 不识别（`inference-cookbook-das#728`）；`0.5.22` 存在重复与乱码 | 海光 2026-12-23 官方模型卡给出完整 8×BW1100 参数与实测精度 |
| **官方精度基线** | 现网业务基线 | `humaneval 98%` / `math_500 99%` / `gsm8k 98%`（README 注明待复测） | **`humaneval 99%`（0pp）/ `math_500 98%`（-1pp）/ `gsm8k 98%`（0pp）** |

### A.2 关键架构与参数核验结论

1. **前置 `sglang-router` 的必要性**：`DP8·EP8` 将 KV 缓存切分至 8 个独立 Rank，不前置 `sglang-router --policy cache_aware --dp-aware` 会导致跨 Rank 缓存漂移与冷 Prefill 激增；该路由方案与免 RBAC Headless DNS Sidecar 已在 `1222` 验证通过，阶段一直接引入并通过 §2.6.1 冷热一致性探针验证 Radix Cache + `DP8` + `DSPARK` 联动正常。
2. **Engram Host Table（`per_rank`）内存与 THP 账本**：`layers.1.engram.*` 与 `layers.14.engram.*`（`engram_num_embeddings=[384006168, 384016682]`，`engram_head_dim=256`）在 FP8 下占 ~189 GiB，INT4 量化后理论减半至 ~95–100 GiB。`per_rank`（`replication: none`）由 8 个 Rank 各持 `1/8` 分片置于匿名主机内存（总占用 ≈ 1 份完整表，**不占 `/dev/shm`**），强依赖 **2 MiB 透明大页（THP）** 与 `--ulimit memlock=-1:-1`。`512Gi` 宿主机须监控加载期 `PageTables`、`Mlocked` 与 `Buffers/Cache`，生产建议预留 `768Gi` RAM。上述 `SGLANG_ENABLE_DSV41_ENGRAM_HOST_TABLE` 环境变量锁定 `sglang-das 0.5.18` 栈，升级上游 SGLang `≥1.0` 时须移除并迁移为 `--engram-config '{"placement":"cpu"}'`。
3. **显式上下文、分块与 DeepEP 裕度**：模型 `max_position_embeddings=1048576`（1M），未显式限制 `--context-length` 会在图捕获阶段引发显存预算飙升或 OOM；阶段一显式锁定 `CONTEXT_LENGTH=262144`、`CHUNKED_PREFILL_SIZE=8192` 与 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=2048`（相对 `8192/8=1024` 留出 2× 裕度，防止异构批或 DSPARK verify 触发 DeepEP 断言崩溃）。
4. **与现网 `1221b` 环境变量互斥**：`1221b` 模板开启了 `SGLANG_ROCM_USE_AITER_MOE=1` 与 `SGLANG_USE_FP8_W8A8_MOE=1`；`1214-INT4-w4a8-engram` 必须全部关闭 AITER 并启用 `SGLANG_USE_W4A8_MASKED_HIPC=1` / `SGLANG_USE_W4A8_CONTIGUOUS_HIPC=1`，严禁混用。
5. **混合量化标度与非对称 MTP**：权重索引同时存在 `.scale`（主干 46,080 组 + MTP 1,152 组）与 `weight_scale_inv`（`wo_a`、`head`、`mtp.2.markov_head.head`），3 层 MTP 非对称（`mtp.0` 含 `main_proj`，`mtp.2` 含 `confidence_head` 与 `markov_head`），须依赖海光 `sglang-das` 运行时。
6. **`20261223.zip/model_card_report.md` 两处勘误**：① 尾部分片 `00047`/`00048`（各 ~101.5 GB）实为 `layers.1.engram.*` 与 `layers.14.engram.*`，非 `embed`/`head`（`embed.weight` 在 `00002`，`head.weight` 在 `00043`）；② `compress_ratios` 共 **43 项**（40 主干层 + 3 MTP 层），非 40 项。

---

## 附录 B：A/B 测试套件与决策规程

### B.1 统一测试套件（复用 `1222` 与 InferBench 口径）

| 套件 | 场景定义 | 核心验证目标 |
| :--- | :--- | :--- |
| **S1** | 短文全并发 Goodput 扫频（`4K`，`C=1..64`） | 刻画各并发档 SLA 合规吞吐与延迟曲线 |
| **S2a** | 单路冷 Prefill（`64K`，`C=1`） | 量化分块大小对冷 `TTFT` 的影响 |
| **S2b** | 长程编码热主场景（`64K→105K`，`C=8 / 16`，`20` 轮，`ignore_eos=True`） | 检验热 `TPOT P95 ≤ 50 ms`（绿区 `≤ 45 ms`）与热命中率 `≥ 85%` |
| **S2d** | 共享 `6K` System Prompt 热点场（`16` 路独立会话） | 验证 `DP8` 均衡度，防止全量新会话聚向单一 Rank |
| **S3** | 超卖长短混合干扰（`C=32 / 64`） | 校验短请求不饿死（`TTFT P95` 恶化 `≤ 20%`）及高并发下 DSPARK 正收益 |
| **S4** | 长稳与摸顶（`30m Soak` + `180K`） | 终胜配置双机合池验证，确认无延迟漂移与显存泄漏 |
| **Q1** | 抽样精度回归（`gsm8k` / `humaneval` / 并行 `tool_call` / 异构并发标识符复述探针） | 守住智力、工具调用与 DSPARK 零单字符篡改底线 |
| **T1** | 全程遥测（`hy-smi` + RAM/`Mlocked` + `/dev/shm` + Worker/Router `/metrics`） | 监控 HBM 峰值、驱逐数、Router 额外延迟与 8-Rank `avg_spec_accept_length` 极差 |

### B.2 P0 淘汰红线与采纳规则

- **P0 淘汰红线（命中任一项立即淘汰并回滚）**：
  1. `</think>` 泄漏、`U+FFFD` 乱码、空 `content > 0` 或并发标识符篡改（`#34189` 回归）；
  2. `num_retracted_reqs > 0` 或非偶发错误率 `> 0.5%`；
  3. 单卡 HBM 峰值 `> 92%` 或触发宿主机 OOM；
  4. 8-Rank `avg_spec_accept_length` 极差 `> 0.8` 或 Router 额外延迟 `≥ 2 ms`；
  5. `Q1` 精度相对 Arm A 回退 `≥ 2pp` 或并行工具调用失败率上升。
- **各轮采纳门槛**：
  - `R1`（DSPARK 步长）：8-Rank 接受率极差收敛至 `≤ 0.4`、`TPOT P95 ≤ 50 ms`（绿区 `≤ 45 ms`）且高并发 `C=32` 保持正收益；
  - `R2`（Router 阈值）：`S2d` 8-Rank 均匀打散且命中率 `≥ 85%`，`105K` 零乒乓冷 Prefill；
  - `R3a`–`R5`（并发/Decode Graph/分块/显存/融合算子）：满足 P0 红线与目标并发 SLA Goodput 提升，且 HBM 峰值 `≤ 88%`。

---

## 附录 C：常见故障与二分定位手册

| 故障现象 | 根因线索 | 处置与二分定位步骤 |
| :--- | :--- | :--- |
| 报 `model type deepseek_v41` 不识别 | 误用 `1221b` 基础镜像 `sglang:0.5.18-dtk26041` 或未设 `PYTHONPATH` | 核对镜像 `RepoDigest` 为海光 `dpskv4` 版本，检查 `/home/sglang/sglang-das/python` |
| 启动或加载期 OOMKill / 94 GiB `hipHostRegister` 失败 | 主机内存不足、未设 `memlock=-1`、Page Cache 未释放或 THP 未开启 | 核对 `free -h`、`cat /sys/kernel/mm/transparent_hugepage/enabled`、`--ulimit memlock=-1:-1`、`HSA_USERPTR_FOR_PAGED_MEM=0`，必要时扩容至 `768Gi` RAM |
| Decode Graph 捕获 OOM | 未显式限制 `--context-length` 或 `MEM_FRACTION_STATIC=0.89` 余量不足 | 确认 §2.4 已传 `CONTEXT_LENGTH=262144`、`CHUNKED_PREFILL_SIZE=8192`，必要时将 `MEM_FRACTION_STATIC` 回调至 `0.85` |
| DeepEP 触发 `dispatch_tokens_per_rank` 断言崩溃 | 异构批或 DSPARK verify 导致单 Rank token 数超过上限 | 按 `>= max(最坏单 rank chunk, 最大 verify batch)` 上调 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK`（`2048` → `4096`） |
| 输出重复、乱码或并发单字符篡改 | DSPARK 草稿头（`#34189`）、Radix Cache 边界、融合算子或反量化路径异常 | 按序二分关闭：① `DSPARK_ENABLED=0` → ② 追加 `--disable-radix-cache`（或设 `SGLANG_UNIFIED_RADIX_TREE_CORE_BACKEND=python`）→ ③ `SGLANG_HCU_FUSED_MHC_BOUNDARY=0` → ④ `SGLANG_USE_LIGHTOP_GROUP_FP8_QUANT=0` |
| 强制 `tool_choice` 落入 `content` | `HYGON-AI/sglang-das#721`（SGLang/XGrammar `structural-tag` 不匹配） | 阶段一 §2.6.3 必测；若复现，提单海光跟进补丁并在调用层做结构化兜底 |
| 单机 `deepep` 初始化超时/挂起 | `NCCL_IB_DISABLE`、`ROCSHMEM_*` 或 `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` 不匹配 | 确认单机 `NCCL_IB_DISABLE=1`，核对 `ROCSHMEM_*` 与 `DISPATCH_TOKENS_PER_RANK`，并按海光 **H3** 反馈微调 |
| `sglang-router` 启动报 URL 解析错或双副本命中率雪崩 | `--worker-urls` 缺 `http://` 协议头，或双副本无会话粘性导致前缀树分裂 | 确认 `--worker-urls "http://127.0.0.1:8001"`；双机合池优先用 `1 Active + 1 Standby`，双活必须在前置网关配置 `X-Session-Id` 一致性哈希 |
