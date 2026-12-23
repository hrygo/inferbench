# 1222 子文档 1 · TP-Only（纯 TP4）参数调优与对照实验实施手册

> **版本**：`v2.0（正式发版）` ｜ **生效日期**：2026-12-22
> **关联文档**：[1222 实验总纲（主文档）](./1222-deepseek-v4-flash-ab-final-plan-2026-12-22.md) ｜ [1221A 纯 TP4 部署方案](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) ｜ [门禁脚本](./specs/1222/gate0_and_preflight_1222.py)
> **适用对象**：推理平台工程师、压测执行工程师。本文提供路线一（`A0 / A1 / A2 / A3` 及 Wave 2 `TP-Best`）的逐参数调优清单、标准启动脚本、压测执行 SOP 与 `#33614` 应急预案。

### 执行前置检查
1. **硬件拓扑**：4 张海光 BW1100 绑定同一 NUMA 节点，避开已知故障卡（如 `HG-234` `HCU[6]`）。
2. **镜像与模型**：基础镜像为 `SGLang 0.5.18+dtk2604`，模型目录 `/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8` 已本地就绪。
3. **工具就绪**：门禁脚本 `specs/1222/gate0_and_preflight_1222.py` 与探针脚本 `scripts/inference/bw1100_bench_parity.py` 可直连目标 Pod `:8000`。

---

## 一、环境与公共基座参数（全臂锁定）

### 1.1 环境变量精确边界
完整继承容器预置的海光 DTK / AITER / LightOp / FlashMLA 算子变量，显式锁定以下配置：

```bash
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1

# DSpark 静态验证必需项（仅 A3 无投机臂移除以下 6 行）
export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1

# 关闭纯 TP4 无关的 EP 算子开关并清理 DeepEP 上限
export SGLANG_USE_LIGHTOP_EP_GATHER=0
export SGLANG_USE_LIGHTOP_EP_MOE_ALIGN=0
export SGLANG_USE_LIGHTOP_EP_SCATTER=0
unset SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK || true
```

### 1.2 公共启动基座参数（全臂统一）
```bash
MODEL_PATH="/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8"
COMMON_ARGS=(
  --model-path "${MODEL_PATH}"
  --served-model-name deepseek-v4-flash
  --model-loader-extra-config '{"enable_multithread_load": "true","num_threads": 64}'
  --trust-remote-code
  --host 0.0.0.0 --port 8000
  --tp-size 4
  --context-length 262144
  --kv-cache-dtype fp8_e4m3
  --mem-fraction-static 0.85
  --schedule-conservativeness 1.0
  --dist-timeout 1800
  --watchdog-timeout 600
  --reasoning-parser deepseek-v4
  --tool-call-parser deepseekv4
  --enable-metrics
  --enable-cache-report
  --disable-flashinfer-autotune
)
```

---

## 二、逐臂参数调优精确对照表

> **CUDA Graph 槽位硬约束**：`max_running_requests × (block_size + 1) ≤ cuda_graph_max_bs`。越界会触发静默回退至 Eager 模式，导致 `TPOT` 显著劣化。

| 实验臂 | `--chunked-prefill-size` | `--schedule-policy` | `--max-running-requests` | `--cuda-graph-max-bs` | `--speculative-algorithm` / `block_size` | Graph 槽位核验 | 参数改动与目标 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`A0`**（基线锚） | `8192` | `fcfs` | `16` | `64` | `DSPARK` / `2` | `16×3=48 ≤ 64` | `1221A` 生产基线，建立本轮统一口径基准 |
| **`A1`** | **`4096`** | `fcfs` | `16` | `64` | `DSPARK` / `2` | `16×3=48 ≤ 64` | 单改分块大小，压低热解码 P95 插入阻塞 |
| **`A2`** | `8192` | **`lpm`** | `16` | `64` | `DSPARK` / `2` | `16×3=48 ≤ 64` | 单改排队策略，验证超卖队列复用与短请求公平性 |
| **`A3`**（质量锚） | `8192` | `fcfs` | `16` | `64` | **移除全部 `--speculative-*`** | `16×1=16 ≤ 64` | 同步移除 6 项 DSpark 环境变量，建立无投机质量金标准 |
| **`A_W2_CHUNK2048`**（Wave 2 条件） | **`2048`** | 继承 `A2` | `16` | `64` | `DSPARK` / `2` | `16×3=48 ≤ 64` | 当 `A1` 热 `TPOT P95` 处于 `50–60 ms` 时触发 |
| **`A_W2_B3`**（Wave 2 条件） | 继承 `A1` | 继承 `A2` | `16` | `64` | `DSPARK` / **`3`** | `16×4=64 ≤ 64` | 当 `A1 ≤ 45 ms` 且无质量退化时探测更高投机步长 |
| **`A_W2_MRR24`**（Wave 2 条件） | 继承 `A1` | 继承 `A2` | **`24`** | **`96`**（同步放宽） | `DSPARK` / `2` | `24×3=72 ≤ 96` | 必须同步放宽 `bs=96` 防 Eager 回退，监控 HBM `≤ 88%` |

### 逐臂统一启动模板（叠加 `COMMON_ARGS`）

```bash
CHUNK_SIZE="${CHUNK_SIZE:-8192}"        # A0/A2: 8192 | A1: 4096 | A_W2_CHUNK2048: 2048
SCHED_POLICY="${SCHED_POLICY:-fcfs}"    # A0/A1: fcfs | A2: lpm
MAX_RUNNING="${MAX_RUNNING:-16}"        # Wave1: 16   | A_W2_MRR24: 24
GRAPH_MAX_BS="${GRAPH_MAX_BS:-64}"      # Wave1: 64   | A_W2_MRR24: 96
DSPARK_BS="${DSPARK_BS:-2}"             # Wave1: 2    | A_W2_B3: 3

exec /usr/bin/python3 /usr/local/bin/sglang serve \
  "${COMMON_ARGS[@]}" \
  --chunked-prefill-size "${CHUNK_SIZE}" \
  --schedule-policy "${SCHED_POLICY}" \
  --max-running-requests "${MAX_RUNNING}" \
  --cuda-graph-max-bs "${GRAPH_MAX_BS}" \
  --speculative-algorithm DSPARK \
  --speculative-draft-model-path "${MODEL_PATH}" \
  --speculative-dspark-block-size "${DSPARK_BS}"

# 注：启动 A3（无投机质量锚）时，不导出 6 项 DSpark 环境变量并移除最后 3 行 --speculative-* 参数
```

---

## 三、单臂标准执行 SOP

按 `A0 → A1 → A2 → A3 → Wave 2` 顺序串行执行，每个实验臂完整走完以下 4 个步骤：

### Step 1 · 臂间清理与硬件隔离
1. 采用 K8s `strategy.type: Recreate`（或 `scale=0 → 更新参数 → scale=1`），禁止使用 `RollingUpdate (maxSurge=1)`。
2. 停机后冷却 **30 秒**，通过 `hy-smi` 确认目标 4 卡无残留进程且显存占用 `< 1%`。
3. 拉起新臂 Pod，等待 `startupProbe` 就绪（冷启动耗时约 `4.5–8 分钟`，配置 `failureThreshold: 60 × 10s`）。

### Step 2 · 开跑前指纹断言与双探针
```bash
# 1) 校验 /get_server_info 与目标臂完全一致（Wave 2 如叠加 lpm，附加 --schedule-policy lpm）
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  assert-arm --url "http://<A_POD_IP>:8000" --arm A1
# Wave 2 示例：--arm A_W2_MRR24 --schedule-policy lpm

# 2) 清空 RadixCache 并校验 kv_evictable_tokens == 0
python3 docs/architecture/inference-optimization/specs/1222/gate0_and_preflight_1222.py \
  flush-cache --url "http://<A_POD_IP>:8000"

# 3) 功能与并发采样探针（重点覆盖 #33614）
python3 scripts/inference/bw1100_bench_parity.py --mode parity \
  --url http://<BASE_URL> --candidate-url http://<A_POD_IP>:8000 \
  --concurrency 8 --burst-samples 32
```

### Step 3 · 顺序执行对称测试套件
1. **开启 `T1` 遥测**（禁用 `--no-env-sample`）：全程采集宿主机 `hy-smi`（1–2 s 间隔）、RAM、`/dev/shm` 及各阶段前后 `/metrics` 快照。
2. **`S1`（短文全并发扫频）**：`4K ctx`、`max_tokens=256`、`ignore_eos=True`，依次执行 `C = 1, 8, 16, 24, 32`，每档前先调 `flush-cache`。
3. **`S2a`（单路冷 Prefill）**：`C=1`、`64K` 冷 Prompt、`max_tokens=64`、`ignore_eos=True`，每次前 `flush-cache`，重复 3 次取中位数。
4. **`S2b`（长程编码热主场景）**：`64K→105K`、`C=8`、`20` 轮、`delta=1333`、`delay=0.5s`、`max_tokens=128`、`ignore_eos=True`。
5. **`S2c`（长文高并发 KV 墙）**：`32–48` 个独立 `64K–105K` 活跃会话多轮交错推进至 `4.5M–6.0M tok` 工作集，记录驱逐起始点、命中率衰减与 `TPOT P95`。
6. **`S3`（超卖混合干扰）**：统一并发 `C=24` 与 `C=32`（4 组 `32K` 前缀 × 4 路 + 8/16 路独立 `2K` 短请求），`ignore_eos=True`，重点核验 `A2 (lpm)` 短请求 `TTFT P95` 较 `A0` 恶化 `≤ 20%`。
7. **`Q1`（五维智力）**：`ignore_eos=False`，执行 `General60` + `Agentic12` + `LCB45` + `Multi-Needle (8K/32K/65K)` + `Parity (c=1)` + `Parity-Burst (C=8, 32 samples)`（`A3` 轻量臂仅跑 `Q1` 全量 + `S1/S2` 单轮）。

### Step 4 · 准出复核与 `TP-Best` 定型
- 核对 P0 准出项：`</think>` 泄漏 `== 0`、`U+FFFD == 0`、空 `content == 0`、`num_retracted_reqs == 0`、HBM 峰值 `≤ 92%`（绿 `≤ 88%`）、`LCB45` 落后 `A3` `< 2` 题。
- 按第二部分条件表完成 Wave 2 探测后，锁定路线一最优配置 **`TP-Best`**。

---

## 四、异常降级与 `#33614` 应急预案

| 异常现象 | 标准处置动作 |
| :--- | :--- |
| 出现 `U+FFFD` 乱码、`watchdog` 重启或 `Parity-Burst` 并发挂死（`#33614`） | 立即在 AI 网关摘流；按 `A3` 配置移除全部 `--speculative-*` 与 6 项 DSpark 环境变量回退无投机模式；待 `sglang:0.5.23-dtk26041-hcu` 交付后升级根治 |
| 探针返回空 `content` 或服务启动异常 | 核对 `SGLANG_RAGGED_VERIFY_MODE=static` 是否完整导出，以及 3 项 EP 环境变量是否全部置 `0` |
| HBM 峰值 `> 92%` 或 OOM | 按序执行三阶降级：`--cuda-graph-max-bs 64 → 32` → `--schedule-conservativeness 1.0 → 1.2` → `--mem-fraction-static 0.85 → 0.82` |
| 单机 8 卡扩容双 `TP-Best` 实例 | 分别硬绑定 NUMA 0（卡 `0–3`）与 NUMA 1（卡 `4–7`），前置 [k8s-sgl-router.yaml](./specs/1222/sgl-router/k8s-sgl-router.yaml)（`--policy cache_aware`） |
