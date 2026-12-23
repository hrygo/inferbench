# 1222 子文档 2 · DP4+EP4 参数调优与对照实验实施手册

> **版本**：`v2.0（正式发版）` ｜ **生效日期**：2026-12-22
> **关联文档**：[1222 实验总纲（主文档）](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) ｜ [1221B DP4+EP4 部署方案](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md) ｜ [子文档 3 · 推理侧路由架构设计](./1222-dp-rank-affinity-service-side-plan-2026-12-22.md)
> **适用对象**：推理平台工程师、压测执行工程师。本文提供路线二（`Gate-0`、`B0 / B1 / B2 / B3 / DP-Prod`）的 9 项必留基座参数、核心换算速查、逐臂调优脚本、均匀 Rank 压测 SOP 及生产态验收流程。

---

## 一、环境、9 项必留基座参数与核心换算速查

### 1.1 环境变量精确边界
完整保留 `SGLang 0.5.18+dtk2604` 容器预置的全部 36 项海光 DTK / AITER / LightOp / FlashMLA / DeepEP / DSpark 环境变量（禁止清零或 `unset`），重点核验以下配置：

```bash
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=128
export SGLANG_USE_LIGHTOP_EP_GATHER=1
export SGLANG_USE_LIGHTOP_EP_MOE_ALIGN=1
export SGLANG_USE_LIGHTOP_EP_SCATTER=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1

# DSpark 静态验证必需项（仅 B1 无投机臂移除以下 6 行）
export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1
```

### 1.2 9 项必留 DP+DeepEP 启动参数（缺项将导致空 `content` 故障）
1. `--enable-dp-attention`
2. `--enable-dp-lm-head`
3. `--load-balance-method total_tokens`（`DP-Prod` 阶段替换为 `prefix_match_bounded`）
4. `--moe-a2a-backend deepep`
5. `--deepep-mode auto`
6. `--deepep-config /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8/ep_config.json`（启动前校验文件存在且非空）
7. `--moe-runner-backend deep_gemm`
8. `--speculative-moe-a2a-backend deepep`（仅 `B1` 无投机臂移除）
9. `--speculative-moe-runner-backend deep_gemm`（仅 `B1` 无投机臂移除）

### 1.3 DP-Attention 核心参数换算与约束速查

| 机制 / 参数 | 生效规则 | 实操标准 |
| :--- | :--- | :--- |
| **`--chunked-prefill-size`** | 在 `--dp 4 --enable-dp-attention` 下，CLI 传参为**全局总值**，单 Rank 实效为 `传入值 / 4` | 目标 `4096/rank` 传 **`16384`**；目标 `2048/rank` 传 **`8192`**；`/get_server_info` 返回单 Rank 实效值 |
| **`--schedule-conservativeness`** | 开启 `--enable-dp-attention` 后引擎内部自动执行 `×0.3`（默认实效 `0.3`） | 默认不传；仅当出现 `num_retracted_reqs > 0` 时显式追加 `--schedule-conservativeness 3.0`（实效 `0.9`） |
| **DeepEP 令牌上限** | 单 Rank 并发令牌须满足 `(max_running_requests / 4) × (block_size + 1) ≤ 128` | 所有臂启动前由脚本自动校验，越界直接中止启动 |

---

## 二、逐臂参数调优精确对照表（严格单变量）

| 实验臂 | `--speculative-dspark-block-size` | `--chunked-prefill-size`（实效/rank） | `--max-running-requests`（/rank） | `--load-balance-method` | 亲和路由方式 | DeepEP 令牌峰值 | 单变量改动与目的 |
| :--- | :---: | :---: | :---: | :---: | :--- | :---: | :--- |
| **`B0`** | `3` | `16384`（`4096`） | `32`（`8`） | `total_tokens` | 压测注入 Gate-0 协议（`2-2-2-2`） | `8×4=32 ≤ 128` | 仅补齐真实前缀亲和，剥离跨 Rank 缓存漂移 |
| **`B1`** | **移除全部 `--speculative-*`** | `16384`（`4096`） | `32`（`8`） | `total_tokens` | 压测注入 Gate-0 协议（`2-2-2-2`） | `8×1=8 ≤ 128` | 仅关闭 DSpark，剥离 4-Rank 接受率偏斜 |
| **`B2`** | **`2`** | `16384`（`4096`） | `32`（`8`） | `total_tokens` | 压测注入 Gate-0 协议（`2-2-2-2`） | `8×3=24 ≤ 128` | 相对 `B0` **单改 `b=3→2`**，保持 `mrr=32` 高并发容量 |
| **`B3`** | `2` | **`8192`（`2048`）** | `32`（`8`） | `total_tokens` | 压测注入 Gate-0 协议（`2-2-2-2`） | `8×3=24 ≤ 128` | 相对 `B2` **单改 `chunk=4096→2048/rank`**，压低锁步阻塞 |
| **`DP-Prod`** | 继承 `DP-Best` | 继承 `DP-Best` | 继承 `DP-Best` | **`prefix_match_bounded`** | 客户端仅透传 `X-Session-Id` | `≤ 32 ≤ 128` | 引擎内原生亲和衍生镜像上线闭环（按 `A2` 结果复核 `lpm`） |

### 逐臂统一启动脚本模板

```bash
MODEL_PATH="/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8"
DEEPEP_CONFIG="${MODEL_PATH}/ep_config.json"
[[ -s "${DEEPEP_CONFIG}" ]] || { echo "[ERROR] missing ep_config.json" >&2; exit 1; }

DSPARK_BS="${DSPARK_BS:-3}"                 # B0: 3 | B2/B3: 2 | B1(无投机): 0（同步移除下方投机参数）
CHUNK_GLOBAL="${CHUNK_GLOBAL:-16384}"       # B0/B1/B2: 16384 (4096/rank) | B3: 8192 (2048/rank)
MAX_RUNNING="${MAX_RUNNING:-32}"            # 默认 32 (8/rank)；高并发过载降级为 24 (6/rank)
LB_METHOD="${LB_METHOD:-total_tokens}"      # B0..B3: total_tokens | DP-Prod: prefix_match_bounded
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

# 注：启动 B1（无投机臂）时，同步移除 6 项 DSpark 环境变量与全部 --speculative-* 参数
```

---

## 三、分阶段标准执行 SOP

### Step 1 · 前置 `Gate-0` 线协议探测（直连 B Pod）
```bash
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  gate0 --url "http://<B_POD_IP>:8000"
```
- **判读标准**：核验输出字段 `recommended_wire_mode` 以及两项断言——`call2_alt_rank_miss_ok == true`（`rank=1` 命中率 `< 0.1`）且 `call3_primary_rank_hit_ok == true`（`rank=0` 命中率 `≥ 0.5`）。
- **执行分支**：输出 `json_body` 或 `http_header` 时，锁定该协议用于 `B0–B3` 压测；输出 `UNSUPPORTED_SKIP_B0` 时，直接跳至 Step 4 使用 `DP-Prod` 衍生镜像开展 B 臂对照。

### Step 2 · 臂间清理与开跑前指纹断言
每次切换实验臂（`B0 → B1 → B2 → B3`）均执行 `Recreate` 停机、30s 冷却与 `hy-smi` 显存 `< 1%` 核验；Pod 就绪后执行：
```bash
# 1) 断言 /get_server_info（校验全量 DP+DeepEP 后端参数与目标臂参数；例：B2）
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  assert-arm --url "http://<B_POD_IP>:8000" --arm B2

# 2) 清空 4 个 Rank 的 RadixCache 并校验 kv_evictable_tokens == 0
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  flush-cache --url "http://<B_POD_IP>:8000"
```

### Step 3 · 压测套件执行与均匀 Rank 控制
1. **开启 `T1` 遥测**：除常规资源指标外，持续记录 4-Rank `avg_spec_accept_length` 极差（绿 `≤ 0.4` / 黄 `0.4–0.8` / 红 `> 0.8`）。
2. **显式均匀分配 Rank**：`S2b (105K C=8)` 压测中，8 个并发 worker 按 `rank = worker_idx % 4` 严格均匀分布（`2-2-2-2`）并输出映射日志，消除随机哈希碰撞对基线测量的干扰。
3. **完整覆盖测试套件**：按序执行 `S1 / S2a / S2b / S2c (长文 KV 墙) / S3 (C=24, 32) / Q1`；每档 `S1` 与每次 `S2a` 前均先执行 `flush-cache`。

### Step 4 · `DP-Prod` 衍生镜像构建与生产态验收
1. **构建 2 层衍生镜像**：将 [prefix_match_bounded.py](./specs/1222/sglang-prefix-match/prefix_match_bounded.py) 集成至 `server_args.py` 与 `data_parallel_controller.py`，按 [Dockerfile](./specs/1222/sglang-prefix-match/Dockerfile) 打包（不重编底层 DTK / DeepEP C++ 算子）。
2. **启动并执行指纹断言**：以 `DP-Best` 参数叠加 `--load-balance-method prefix_match_bounded` 启动，校验配置：
   ```bash
   python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
     assert-arm --url "http://<B_POD_IP>:8000" --arm B_PROD --base-arm B3
   # 若叠加 lpm，附加：--schedule-policy lpm
   ```
3. **三项生产态验收（客户端仅透传 `X-Session-Id`，不传 `routed_dp_rank`）**：
   - **性能等价性**：`S2b` 热 `TPOT P95` 与缓存命中率相对 `DP-Best` 偏差 `≤ 3%`。
   - **共享大 System Prompt 打散**：8 个不同 `X-Session-Id` 携带相同 `6K` System Prompt，验证请求均匀分布于全部 4 个 Rank。
   - **按长度分级溢出**：短文（`2K`）8 路同键并发自动溢出均衡；长文（`105K`）在 `primary_load < 8` 时保持主 Rank 零乒乓冷 Prefill，仅触及 `per_rank_mrr=8` 时溢出且 `num_retracted_reqs == 0`。

---

## 四、按需降级与应急回退操作表

| 触发条件 | 精确参数调整动作 |
| :--- | :--- |
| 4-Rank `avg_spec_accept_length` 极差 `> 0.8` | 将 `--speculative-dspark-block-size` 由 `3` 降至 `2` |
| 亲和生效后热 `TPOT P95` 仍 `> 50 ms` | 将 `--chunked-prefill-size` 由 `16384`（`4096/rank`）降至 `8192`（`2048/rank`） |
| `S1 (C=32)` / `S3` 高并发拥塞或 `num_retracted_reqs > 0` | 将 `--max-running-requests` 由 `32` 降至 `24`（`6/rank`），或显式追加 `--schedule-conservativeness 3.0`（实效 `0.9`） |
| `hy-smi` HBM 峰值 `> 92%` | 依次下调 `--cuda-graph-max-bs 64 → 32`，必要时下调 `--mem-fraction-static 0.85 → 0.82` |
| `DP-Prod` 新调度策略异常 | 将 `--load-balance-method` 切回 `total_tokens` 重建 Pod，或通过 AI 网关摘流切换至 `A` 上游 |
