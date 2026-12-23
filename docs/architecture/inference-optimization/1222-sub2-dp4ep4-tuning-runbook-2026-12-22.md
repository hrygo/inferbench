# 1222 子文档 2 · DP4+EP4 与 `sglang-router` 调优及多 Pod 叠加实施手册

> **版本**：`v2.1（含 Wave 0 线上原参对照、sglang-router DP-Aware 与 1→2→4 Pod 叠加）` ｜ **生效日期**：2026-12-23
> **关联文档**：[1222 实验总纲（主文档）](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) ｜ [1221B DP4+EP4 部署方案](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md) ｜ [子文档 3 · 路由与 K8s 编排设计](./1222-dp-rank-affinity-service-side-plan-2026-12-22.md)
> **硬件拓扑**：2 台测试机 × 单机 8 张海光 BW1100（共 16 卡）；单实例占 4 卡（绑定单 NUMA 节点，单机最多 2 Pod，双机最多 4 Pod）。
> **适用对象**：推理平台工程师、压测执行工程师。本文提供当前线上启动脚本诊断、`Gate-0A/0B` 双门禁、`Wave 0` 到 `Wave 2.5` 单 Pod 逐臂调优脚本，以及 `1 → 2 → 4 Pod` 多实例 K8s 叠加验收流程。

---

## 一、当前线上启动参数诊断、环境变量与 9 项必留基座

### 1.1 当前内部测试启动脚本 4 处高危缺陷诊断
对照当前线上启动命令（`--chunked-prefill-size 8192 --max-running-requests 100 --cuda-graph-max-bs 16 --mem-fraction-static 0.80 --speculative-num-steps 1 --speculative-eagle-topk 1 --load-balance-method total_tokens`），除无内容感知路由导致跨 Rank 缓存命中率下降外，还存在 4 处独立性能/稳定性隐患：

| 诊断项 | 当前线上值 | 实际危害 | Wave 1 起修正值 |
| :--- | :--- | :--- | :--- |
| **DSpark 步长隐式回落** | 仅传 `--speculative-num-steps 1 --speculative-eagle-topk 1`，未传 `--speculative-dspark-block-size` | EAGLE 参数对 DSpark 无效，省略 `block_size` 静默回落默认 **`5`**，触发 `#33800` 及 4-Rank 接受率极差 `1.28–1.98` | 移除无效 EAGLE 参数，显式指定 `--speculative-dspark-block-size 3`（Wave 2 调优至 `2`） |
| **DeepEP 越界 + Graph 回退** | `--max-running-requests 100`（`25/rank`）+ `--cuda-graph-max-bs 16` | `b=5` 时单 Rank 峰值 `25×6=150 > 128`（DeepEP 上限）；`bs=16` 下并发 `>2` 即静默退回 Eager 模式导致 `TPOT` 飙升 | 锁定 `mrr=32`（`8/rank`）+ `cuda-graph-max-bs=64`（`8×4=32 ≤ 128`） |
| **KV 容量与精度未显式锁定** | `--mem-fraction-static 0.80`，未传 `--kv-cache-dtype` | 较 `0.85` 少约 `36.5%` KV 空间，缩短高并发缓存驻留时长 | 显式 `--kv-cache-dtype fp8_e4m3` + `--mem-fraction-static 0.85` |
| **HIP 变量名与超长超时** | `PYTORCH_HIP_ALLOC_EXPANDABLE_SEGMENTS=True`；`dist-timeout 10000` / `watchdog 3600` | PyTorch HIP 标准变量为 `PYTORCH_HIP_ALLOC_CONF=expandable_segments:True`；超长超时掩盖进程卡死 | 同时导出标准 `PYTORCH_HIP_ALLOC_CONF`；超时收敛为 `1800 / 600` |

### 1.2 环境变量精确边界（保留全部预置算子与 ROCSHMEM 变量）
完整保留当前镜像全部 36+ 项海光 DTK / ROCSHMEM / AITER / LightOp / FlashMLA / DeepEP / DSpark 环境变量（**严禁清零或 `unset` 任何 EP/ROCSHMEM 变量**），并在 `Wave 1` 起补齐标准 `PYTORCH_HIP_ALLOC_CONF`：

```bash
# 通信与内存分配（保留现场 ROCSHMEM 与 HIP 配置）
export PORT=8000
export HF_HUB_OFFLINE=1
export TRANSFORMERS_OFFLINE=1
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export PYTORCH_HIP_ALLOC_EXPANDABLE_SEGMENTS=True
export NCCL_IB_DISABLE=1
export ROCSHMEM_DISABLE_HDP_FLUSH=1
export ROCSHMEM_GDA_NUM_QPS_DEFAULT_CTX=288
export ROCSHMEM_HEAP_SIZE=3173741824

# DeepEP / LightOp / AITER / FlashMLA 算子栈（全部保持与现场一致）
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=128
export SGLANG_OPT_USE_FUSED_STORE_CACHE=false
export SGLANG_OPT_USE_FUSED_HASH_TOPK=true
export SGLANG_OPT_SWIGLU_CLAMP_FUSION=false
export SGLANG_TOPK_TRANSFORM_512_TORCH=false
export SGLANG_OPT_USE_JIT_KERNEL_FUSED_TOPK=true
export SGLANG_JIT_DEEPGEMM_PRECOMPILE=0
export SGLANG_USE_AITER_AG=0
export SGLANG_ROCM_USE_AITER_MOE=1
export SGLANG_USE_OPT_CAT=1
export SGLANG_USE_FUSED_MLA_CAT=1
export SGLANG_USE_LIGHTOP_GROUP_FP8_QUANT=1
export SGLANG_USE_FUSED_DPSKV4_SILU_MUL_FP8_QUANT=1
export SGLANG_USE_LINEAR_BF16_FP32_USE_BLASLT=1
export SGLANG_APPLY_CONFIG_BACKUP=none
export SGLANG_ROCM_USE_AITER_TILELANG_MHC=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1
export SGLANG_OPT_FLASHMLA_SPARSE_PREFILL=1
export SGLANG_USE_LIGHTOP=1
export SGLANG_USE_DPSKV4_LIGHTOP_QUANT_K_CACHE=1
export SGLANG_USE_DPSKV4_LIGHTOP_RMSNORM=1
export SGLANG_USE_FUSED_DPSKV4_QNORM_ROPE_KV_ROPE_QUANT=1
export SGLANG_USE_LIGHTOP_EP_MOE_ALIGN=1
export SGLANG_USE_LIGHTOP_EP_SCATTER=1
export SGLANG_USE_LIGHTOP_EP_GATHER=1
export SGLANG_USE_LIGHTOP_TOPK_IDS_POSTPROCESS=1
export SGLANG_USE_FP8_W8A8_MOE=1
export SGLANG_USE_DEEPGEMM_MOE=1
export SGLANG_OPT_FP8_WO_A_GEMM=0

# DSpark 静态验证必需项（仅 B1 无投机臂移除以下 6 行）
export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1
```

### 1.3 9 项必留 DP+DeepEP 启动参数（缺项将导致空 `content` 故障）
1. `--enable-dp-attention`
2. `--enable-dp-lm-head`
3. `--load-balance-method total_tokens`（Router 主线保持 `total_tokens` 作为未显式定向请求的兜底；仅走备选方案 2 时改为 `prefix_match_bounded`）
4. `--moe-a2a-backend deepep`
5. `--deepep-mode auto`
6. `--deepep-config /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8/ep_config.json`（启动前校验文件存在且非空）
7. `--moe-runner-backend deep_gemm`
8. `--speculative-moe-a2a-backend deepep`（仅 `B1` 无投机臂移除）
9. `--speculative-moe-runner-backend deep_gemm`（仅 `B1` 无投机臂移除）

### 1.4 DP-Attention 核心参数换算与约束速查

| 机制 / 参数 | 生效规则 | 实操标准 |
| :--- | :--- | :--- |
| **`--chunked-prefill-size`** | 在 `--dp 4 --enable-dp-attention` 下，CLI 传参为**全局总值**，单 Rank 实效为 `传入值 / 4` | 目标 `4096/rank` 传 **`16384`**；目标 `2048/rank` 传 **`8192`**；`/get_server_info` 返回单 Rank 实效值 |
| **`--schedule-conservativeness`** | 开启 `--enable-dp-attention` 后引擎内部自动执行 `×0.3`（默认实效 `0.3`） | 默认不传；仅当出现 `num_retracted_reqs > 0` 时显式追加 `--schedule-conservativeness 3.0`（实效 `0.9`） |
| **DeepEP 令牌上限** | 单 Rank 并发令牌须满足 `(max_running_requests / 4) × (block_size + 1) ≤ 128` | Wave 1 起所有臂启动前由脚本自动校验，越界直接中止启动 |

---

## 二、逐臂参数调优精确对照表（先 1 Pod 4 卡对照，再多 Pod 叠加）

| 实验臂 | 规模 | `dspark_block_size` | `chunked_prefill`（/rank） | `mrr`（/rank） | `graph_max_bs` / `mem` | 路由方式 | DeepEP 峰值 | 单变量改动与目的 |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- | :---: | :--- |
| **`B_CUR`**（Wave 0 原参锚） | 1 Pod | 未传（隐式 `5`） | `8192`（`2048`） | `100`（`25`） | `16` / `0.80` | 直连 `total_tokens` | `150 > 128`（风险） | 复现当前线上脚本在统一套件下的命中率下降与延迟基线 |
| **`B_CUR+Router`**（Wave 0） | 1 Pod | 未传（隐式 `5`） | `8192`（`2048`） | `100`（`25`） | `16` / `0.80` | **`sglang-router --dp-aware`** | `150 > 128`（风险） | **纯隔离验证仅加 Router 的命中率拉升效果**，同时验证不修正引擎参数时延迟仍受限 |
| **`B0_DIR`**（Wave 1 理想锚） | 1 Pod | **`3`** | **`16384`（`4096`）** | **`32`（`8`）** | **`64` / `0.85`** | 压测直连 `2-2-2-2` 亲和 | `32 ≤ 128` | 修正 4 处参数缺陷，标定单 Pod 理想亲和性能上限 |
| **`B0_RTR`**（Wave 1 Router 锚） | 1 Pod | `3` | `16384`（`4096`） | `32`（`8`） | `64` / `0.85` | **`sglang-router --dp-aware`** | `32 ≤ 128` | vs `B0_DIR`：校验 Router 近似 Radix 树相对理想亲和偏差 `≤ 3%`、额外开销 `< 2 ms` |
| **`B1`**（Wave 1 无投机锚） | 1 Pod | **移除投机** | `16384`（`4096`） | `32`（`8`） | `64` / `0.85` | 压测直连 `2-2-2-2` 亲和 | `8 ≤ 128` | 剥离 4-Rank 接受率偏斜，标定纯 `DP4+EP4` 解码延迟底线 |
| **`B2`**（Wave 2 单变量） | 1 Pod | **`2`** | `16384`（`4096`） | `32`（`8`） | `64` / `0.85` | `sglang-router --dp-aware` | `24 ≤ 128` | 相对 `B0_RTR` 单改 `b=3→2`，收敛 4-Rank 接受率极差至 `≤ 0.4` |
| **`B3`**（Wave 2 单变量） | 1 Pod | `2` | **`8192`（`2048`）** | `32`（`8`） | `64` / `0.85` | `sglang-router --dp-aware` | `24 ≤ 128` | 相对 `B2` 单改 `chunk=4096→2048/rank`，压低跨 Rank 锁步阻塞至 `P95 ≤ 50 ms` |
| **`B_RTR_TUNE`**（Wave 2.5） | 1 Pod | 继承 `B2/B3` | 继承 `B2/B3` | `32`（`8`） | `64` / `0.85` | 调优 Router `cache/balance` 阈值 | `≤ 32 ≤ 128` | 攻克 `S2d` 共享 6K System Prompt 热点与 `105K` 长文防溢出冷 Prefill |
| **`DP-Prod`**（阶段 3 叠加） | **1→2→4 Pod**（4→8→16 卡） | 继承 `DP-Best` | 继承 `DP-Best` | `32/Pod` | `64` / `0.85` | **`sglang-router --dp-aware` + Headless DNS Sidecar** | `≤ 32/Pod` | 验证单机双 Pod（8 卡）与跨 2 机 2–4 Pod（8–16 卡）全局命中、线性扩展与 `S5` 弹性排空 |

### 2.1 Wave 0 启动模板（原样复现 `B_CUR` / `B_CUR+Router`）
直接使用现场现有启动命令，确保 Wave 0 对照零偏差：
```bash
exec /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8 \
  --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": "true","num_threads": 64}' \
  --trust-remote-code \
  --host 0.0.0.0 --port 8000 \
  --tp-size 4 --ep 4 --dp 4 \
  --context-length 262144 \
  --chunked-prefill-size 8192 \
  --max-running-requests 100 \
  --cuda-graph-max-bs 16 \
  --mem-fraction-static 0.80 \
  --dist-timeout 10000 --watchdog-timeout 3600 \
  --speculative-algorithm DSPARK \
  --speculative-draft-model-path /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8 \
  --speculative-num-steps 1 --speculative-eagle-topk 1 \
  --moe-a2a-backend deepep --deepep-mode auto \
  --deepep-config /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8/ep_config.json \
  --speculative-moe-a2a-backend deepep --speculative-moe-runner-backend deep_gemm \
  --moe-runner-backend deep_gemm \
  --reasoning-parser deepseek-v4 --tool-call-parser deepseekv4 \
  --enable-metrics --enable-cache-report \
  --enable-dp-attention --enable-dp-lm-head \
  --load-balance-method total_tokens \
  --disable-flashinfer-autotune
```

### 2.2 Wave 1 / Wave 2 / DP-Prod 统一 Worker 启动模板
```bash
MODEL_PATH="/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8"
DEEPEP_CONFIG="${MODEL_PATH}/ep_config.json"
[[ -s "${DEEPEP_CONFIG}" ]] || { echo "[ERROR] missing ep_config.json" >&2; exit 1; }

DSPARK_BS="${DSPARK_BS:-3}"                 # B0: 3 | B2/B3: 2 | B1(无投机): 0（同步移除下方投机参数与 6 项 DSpark 变量）
CHUNK_GLOBAL="${CHUNK_GLOBAL:-16384}"       # B0/B1/B2: 16384 (4096/rank) | B3: 8192 (2048/rank)
MAX_RUNNING="${MAX_RUNNING:-32}"            # 默认 32 (8/rank)；高并发过载降级为 24 (6/rank)
LB_METHOD="${LB_METHOD:-total_tokens}"      # Router 主线保持 total_tokens；仅备选方案 2 改 prefix_match_bounded
SCHED_POLICY="${SCHED_POLICY:-fcfs}"        # 默认 fcfs；DP-Best 按 A2 结论复核 lpm

# DeepEP 令牌上限强校验
PER_RANK_TOKENS=$(( (MAX_RUNNING / 4) * (DSPARK_BS + 1) ))
[[ "${PER_RANK_TOKENS}" -le 128 ]] || { echo "[ERROR] DeepEP overflow: ${PER_RANK_TOKENS}" >&2; exit 1; }

exec /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path "${MODEL_PATH}" \
  --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": "true","num_threads": 64}' \
  --trust-remote-code \
  --host 0.0.0.0 --port 8000 \
  --tp-size 4 --dp 4 --ep 4 \
  --enable-dp-attention --enable-dp-lm-head \
  --load-balance-method "${LB_METHOD}" \
  --schedule-policy "${SCHED_POLICY}" \
  --moe-a2a-backend deepep --deepep-mode auto --deepep-config "${DEEPEP_CONFIG}" \
  --moe-runner-backend deep_gemm \
  --speculative-moe-a2a-backend deepep --speculative-moe-runner-backend deep_gemm \
  --context-length 262144 --kv-cache-dtype fp8_e4m3 --mem-fraction-static 0.85 \
  --chunked-prefill-size "${CHUNK_GLOBAL}" \
  --max-running-requests "${MAX_RUNNING}" \
  --cuda-graph-max-bs 64 \
  --dist-timeout 1800 --watchdog-timeout 600 \
  --reasoning-parser deepseek-v4 --tool-call-parser deepseekv4 \
  --speculative-algorithm DSPARK \
  --speculative-draft-model-path "${MODEL_PATH}" \
  --speculative-dspark-block-size "${DSPARK_BS}" \
  --enable-metrics --enable-cache-report --disable-flashinfer-autotune
```

### 2.3 `sglang-router` 调优参数档位（`Wave 0` / `B0_RTR` / `B_RTR_TUNE`）
> **铁律**：必须携带 `--policy cache_aware --dp-aware`；在智算平台 K8s 中不传 `--service-discovery`，而是由同 Pod 的 `dns_worker_sync.py` Sidecar 通过 Headless Service DNS 自动调用动态管理 API 维护 Worker 列表（完整 YAML 见 [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml)）。

| Router 调优档位 | `--cache-threshold` | `--balance-abs-threshold` | `--balance-rel-threshold` | 适用场景与验证目标 |
| :--- | :---: | :---: | :---: | :--- |
| **默认平衡档（`R_DEF`）** | `0.5` | `4` | `1.5` | `B_CUR+Router` / `B0_RTR` / `B2` / `B3` 基线档位 |
| **长文强亲和档（`R_LONG`）** | `0.3` | `6` | `2.0` | 若 `S2b (105K)` 观测到长文偶发溢出冷 Prefill，放宽平衡阈值减少跨 Rank 乒乓 |
| **共享前缀打散档（`R_SPREAD`）** | `0.6` | `2` | `1.25` | 若 `S2d (共享 6K System Prompt)` 出现前几轮聚向单一 Rank，收紧平衡阈值加速向 4/8 Rank 打散 |

---

## 三、分阶段标准执行 SOP

### Step 1 · 前置双门禁 `Gate-0A`（Worker）+ `Gate-0B`（Router 联调）
在 1 个运行中的 `DP4+EP4` Worker Pod（4 卡）上顺序执行两项探测：

```bash
# 1) Gate-0A：直连 Worker Pod，验证三步异 Rank 负对照（rank=0 预热 -> rank=1 必 MISS -> rank=0 必 HIT）
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  gate0 --url "http://<B_POD_IP>:8000"

# 2) Gate-0B：经 sglang-router (--policy cache_aware --dp-aware) 联调探针
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  gate0-router --router-url "http://<ROUTER_IP>:8000" --worker-url "http://<B_POD_IP>:8000"
```
- **通过判据**：
  - `Gate-0A`：`call2_alt_rank_miss_ok == true`（`< 0.1`）且 `call3_primary_rank_hit_ok == true`（`≥ 0.5`）；
  - `Gate-0B`：Router `/readiness == 200`、已注册 Worker 包含目标 Pod、经 Router 连发同前缀两轮请求 `call2_hit_ok == true`（`≥ 0.5`）且零 `DPRoutingUnavailable`。
- **回退分支**：若 `Gate-0B` 证实 `0.5.18+dtk2604` 特定镜像与 `sglang-router --dp-aware` 协议不兼容（如 Router 发送的 Header/字段与引擎期望错配），记录完整抓包证据，并立即切至 [子文档 3 · 备选方案 2](./1222-dp-rank-affinity-service-side-plan-2026-12-22.md#四备选方案引擎内-prefix_match_bounded) 执行单 Pod 内闭环。

### Step 2 · 单实例 1 Pod（4 卡）串行对照（`Wave 0 → Wave 1 → Wave 2 → Wave 2.5`）
每次切换实验臂均严格执行 `Recreate` 停机 → 冷却 30s → `hy-smi` 显存 `< 1%` → 拉起新臂 → 指纹断言 → 清空 RadixCache（若走 Router 链路，同步重启 Router Pod 清空近似前缀树）：

```bash
# 1) 指纹断言示例（Wave 0 用 B_CUR；Wave 1/2 用 B0/B1/B2/B3）
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  assert-arm --url "http://<B_POD_IP>:8000" --arm B_CUR

# 2) 清空 4 个 Rank 的 RadixCache 并校验 kv_evictable_tokens == 0
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  flush-cache --url "http://<B_POD_IP>:8000"
```

1. **Wave 0 聚焦对照（`B_CUR` vs `B_CUR+Router`）**：重点跑 `S1 (C=1, 8, 16)` + `S2b (105K C=8)` + `T1`，直观记录命中率与 `TPOT P50/P95` 变化，验证“仅上 Router 救命中、不改参数仍卡延迟”。
2. **Wave 1 理想上限与 Router 对齐（`B0_DIR` vs `B0_RTR` / `B1`）**：
   - `B0_DIR` 压测脚本按 `rank = worker_idx % 4` 均匀注入（`2-2-2-2`）；
   - `B0_RTR` 切至 `sglang-router` 入口（客户端不传任何 Rank 字段，仅透传 `X-Session-Id`），核验 `S2b` 与 `B0_DIR` 偏差 `≤ 3%`、Router 额外延迟 `< 2 ms`。
3. **Wave 2 单变量深调（`B2` → `B3`）**：固定经 `sglang-router` 完整跑通 `S1 / S2a / S2b / S2c / S3 / Q1 / T1`，收敛出单 Pod 引擎最优组合 `DP-Best`。
4. **Wave 2.5 Router 阈值调优（`B_RTR_TUNE`）**：在 `DP-Best` 上执行 **`S2d`（8 路独立会话共享 6K System Prompt）** + `S2b (105K)` + `S3`，在 `R_DEF / R_LONG / R_SPREAD` 三档中选择均衡度与命中率综合最优参数。

### Step 3 · 多 Pod 逐级叠加与 K8s 弹性验收（依托 2 台 8 卡测试机 = 16 卡）
在单实例 `DP-Best + Router` 收敛达标后，按以下三阶向上叠加验证：

| 叠加阶次 | 拓扑规划（2 台 × 8 卡 BW1100） | 服务发现与压测重点 | 准出标准 |
| :--- | :--- | :--- | :--- |
| **阶次 1：单机 1 Pod（4 卡 / 4 Rank）** | 节点 1 NUMA 0（卡 `0–3`） | 完成 Step 2 全套单变量调优与 `assert-arm` | 热 `TPOT P95 ≤ 50 ms`（绿 `≤ 45 ms`），命中率 `≥ 85%` |
| **阶次 2：单机 2 Pod（8 卡 / 8 Rank）** | 节点 1 NUMA 0（卡 `0–3`）+ NUMA 1（卡 `4–7`，避开故障卡） | 同一 Headless Service 挂载 2 Pod；`dns_worker_sync.py` 自动发现 2 个 Pod IP → Router 展开 8 个虚拟 Rank；压测并发翻倍（`S2b C=16`、`S2d 16 会话`、`S1 C=1..64`） | ① `S1/S2b` 有效吞吐较单 Pod 提升 `≥ 1.8×`；② 跨 Pod + 跨 Rank 命中率 `≥ 85%`；③ 8-Rank 分布均衡无热点 |
| **阶次 3：跨机 2–4 Pod（8–16 卡 / 8–16 Rank）** | 节点 1（1–2 Pod）+ 节点 2（1–2 Pod），Router 跨节点部署 | 执行 **`S5` 弹性扩缩与故障排空演练**：在持续 `S2b` 流量下，先由 2 Pod 扩至 3–4 Pod，再优雅缩容/滚动重启 1 个 Worker Pod；同步校验多副本 Router 入口一致性哈希粘性 | ① 新 Pod `Ready` 后 `≤ 15s` 自动注册并分摊流量；② 缩容/重启 Pod 经 `preStop` 排空，存量长请求 **0 报错 / 0 断连**；③ 路由切换期全局命中率平滑恢复 |

---

## 四、按需降级与应急回退操作表

| 触发条件 | 精确参数调整动作 |
| :--- | :--- |
| `Gate-0B` 显示 Router `--dp-aware` 与 `0.5.18+dtk2604` 协议不兼容 | 单 Pod 内部切换 [子文档 3 · 备选方案 2](./1222-dp-rank-affinity-service-side-plan-2026-12-22.md#四备选方案引擎内-prefix_match_bounded)（`--load-balance-method prefix_match_bounded`），多 Pod 跨实例层继续保留 `sglang-router --policy cache_aware` |
| `S2d` 共享 6K System Prompt 聚向单一 Rank | 收紧 Router 阈值至 `R_SPREAD`（`--balance-abs-threshold 2 --balance-rel-threshold 1.25 --cache-threshold 0.6`）；若仍偏斜，评估改用备选方案 2 按 `X-Session-Id` 强制打散 |
| `S2b (105K)` 出现长文偶发冷 Prefill 乒乓 | 放宽 Router 阈值至 `R_LONG`（`--balance-abs-threshold 6 --balance-rel-threshold 2.0 --cache-threshold 0.3`） |
| 4-Rank `avg_spec_accept_length` 极差 `> 0.8` | 将 `--speculative-dspark-block-size` 由 `3` 降至 `2` |
| 亲和生效后热 `TPOT P95` 仍 `> 50 ms` | 将 `--chunked-prefill-size` 由 `16384`（`4096/rank`）降至 `8192`（`2048/rank`） |
| `S1 (C=32)` / `S3` 高并发拥塞或 `num_retracted_reqs > 0` | 将 `--max-running-requests` 由 `32` 降至 `24`（`6/rank`），或显式追加 `--schedule-conservativeness 3.0`（实效 `0.9`） |
| `hy-smi` HBM 峰值 `> 92%` | 依次下调 `--cuda-graph-max-bs 64 → 32`，必要时下调 `--mem-fraction-static 0.85 → 0.82` |
| Sidecar 同步异常或 Router 故障 | AI 网关摘流切至备用池或直连单 Pod Service 应急，排查 `dns-worker-sync` 容器日志与 Headless DNS 解析 |
