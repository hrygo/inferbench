# 1221B · DeepSeek-V4-Flash DP4+EP4 + DSpark 生产部署方案

> **文档编号**：`1221B` ｜ **适用场景**：`>16K~256K` 长程编码 ｜ **部署规模**：1 个实例（4 张海光 BW1100 独占整卡），与线上原版方案 B（`DP4+EP4 + DSpark b=5`）及 [1221A 实例](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) 并行对照 ｜ **适用引擎**：`SGLang 0.5.18+dtk2604`

## 1. 方案概览

| 维度 | 生产配置 | 关键说明 |
| --- | --- | --- |
| **模型与权重** | `DeepSeek-V4-Flash-0731-Channel-FP8-w8a8` | 本地 NVMe 路径 `/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8` |
| **对外模型名** | `deepseek-v4-flash` | `--served-model-name deepseek-v4-flash` |
| **硬件与隔离** | 海光 BW1100 × 4 卡（独占整卡） | 避开故障/待拷机卡（如 `HG-234` 的 `HCU[6]`） |
| **引擎与拓扑** | `SGLang 0.5.18+dtk2604` · `TP4+DP4+EP4` | DeepEP + `deep_gemm`；每 Rank `attn_tp=1`，天然免疫 `#33614` |
| **投机解码** | `DSPARK` · `block_size=3`（`draft=4`） | 显式锁定 `3`（保守备选 `2`），严禁省略回落 `5`；移除无效 EAGLE 参数 |
| **上下文与 KV 精度** | `262144`（256K）· 显式 `fp8_e4m3` | 实测每 Rank KV 约 `3,376,640 tokens`（`29.08 GiB/卡`），4 Rank 合计 `13.51M tokens` |
| **并发与图捕获** | `max_running=32`（`8/rank`）· `cuda_graph_max_bs=64` | 扩展上限 `48`（`12/rank`）；DeepEP 单 Rank 峰值 `32 ≤ 128` |
| **分块与准入** | `chunked_prefill_size=16384`（实效 `4096/rank`） | **不传 `--schedule-conservativeness`**（DP-Attn 源码固定 `×0.3`）；`enable_mixed_chunk=false` |
| **显存与模板** | `mem_fraction_static=0.85` · `chat_template=null` | 较 `0.80` 释放 `+36.5%` KV 容量；维持 `null` 保持 `</think>` 零泄漏 |
| **缓存亲和（P0）** | 网关注入 `routed_dp_rank = hash(session_id) % 4` | 防止多轮长文在 4 个 DP Rank 间重复冷 Prefill；含 `DPRoutingUnavailable` 剥离重试 |
| **运行时保护** | `dist_timeout=1800` · `watchdog_timeout=600` | K8s `startupProbe ≥ 10 分钟`，发布策略 `Recreate` |

### 相对线上原版方案 B 的核心差异

| 参数 / 配置 | 线上原版方案 B | 1221B |
| --- | :---: | :---: |
| `--speculative-dspark-block-size` | 未传（默认 `5`，踩 `#33800`） | **`3`**（备选 `2`） |
| `--speculative-num-steps` / `--speculative-eagle-topk` | `1` / `1`（对 DSpark 无效） | **移除** |
| `--chunked-prefill-size` | `8192`（实效 `2048/rank`） | **`16384`**（实效 **`4096/rank`**） |
| `--max-running-requests` | `100`（`25/rank`，DeepEP 越界 `150>128`） | **`32`**（`8/rank`，上限 `48`） |
| `--cuda-graph-max-bs` | `16`（并发 `>2` 退出 Graph） | **`64`** |
| `--mem-fraction-static` | `0.80`（KV `21.52 GiB/卡`） | **`0.85`**（KV `29.08 GiB/卡`） |
| `--kv-cache-dtype` | 隐式 `fp8_e4m3` | **显式 `fp8_e4m3`** |
| `--dist-timeout` / `--watchdog-timeout` | `10000` / `3600` | **`1800` / `600`** |
| 网关 `routed_dp_rank` | 无 | **`hash(session_id) % 4` + 剥离重试** |

## 2. 架构与路由拓扑

```mermaid
flowchart TB
    GW["AI Gateway（SEC-01：仅放行 /v1/*）<br/>① 按 Session Sticky 将 >16K~256K 会话锁定在本实例<br/>② 注入 routed_dp_rank = hash(session_id) % 4（遇 DPRoutingUnavailable 剥离重试一次）"]

    subgraph POD["1221B 实例（1 个 / 4 卡 · TP4 + DP4 + EP4）"]
        direction LR
        R0["DP Rank 0<br/>attn_tp=1（免疫 #33614）<br/>mrr=8 / chunk=4096<br/>独立 KV ~3.38M tok"]
        R1["DP Rank 1<br/>attn_tp=1（免疫 #33614）<br/>mrr=8 / chunk=4096<br/>独立 KV ~3.38M tok"]
        R2["DP Rank 2<br/>attn_tp=1（免疫 #33614）<br/>mrr=8 / chunk=4096<br/>独立 KV ~3.38M tok"]
        R3["DP Rank 3<br/>attn_tp=1（免疫 #33614）<br/>mrr=8 / chunk=4096<br/>独立 KV ~3.38M tok"]
    end

    GW --> R0
    GW --> R1
    GW --> R2
    GW --> R3

    EP["EP=4 DeepEP All-to-All（4 Rank 锁步同步）<br/>每 Rank Dispatch Token 峰值 = 8 × (3+1) = 32 ≤ 128"]
    R0 <--> EP
    R1 <--> EP
    R2 <--> EP
    R3 <--> EP
```

### 核心设计约束

1. **必须完整保留 9 项 DP+DeepEP 参数**：遗漏后端参数会导致运行态退回 `moe_a2a_backend="none"` / `moe_runner_backend="auto"` / `load_balance_method="round_robin"`，引发空 `content`（`finish_reason=length`）故障。清单见第 4.2 节。
2. **`--schedule-conservativeness` 源码机制**：SGLang 在 `--enable-dp-attention` 开启时自动执行 `schedule_conservativeness *= 0.3`，因此默认不传（实效 `0.3`），通过 `max_running_requests=32`（`8/rank`）从源头控制 4-Rank 锁步争用；仅当实测出现 `num_retracted_reqs > 0` 时，才显式传 **`--schedule-conservativeness 3.0`**（实效 `0.9`）。
3. **DeepEP 越界校验公式**：
   $$\text{per\_rank\_mrr} \times (\text{block\_size} + 1) \le \text{SGLANG\_DEEPEP\_NUM\_MAX\_DISPATCH\_TOKENS\_PER\_RANK}$$
   默认档 `8 × (3 + 1) = 32 ≤ 128`，扩展档 `12 × (3 + 1) = 48 ≤ 128`。
4. **环境变量精确边界**：**完整保留容器镜像预置的全部 36 项海光 DTK/AITER/LightOp/FlashMLA/DeepEP/DSpark 环境变量**（含 `SGLANG_RAGGED_VERIFY_MODE=static` 与 3 项 `SGLANG_USE_LIGHTOP_EP_*=1`），严禁 `unset` 或置零。
5. **MLA 调度兼容**：保持 `enable_mixed_chunk=false`，避免与 `SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1` 冲突。

## 3. 部署前检查（Step 1）

1. **配置文件强校验**：确认 `/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8/ep_config.json` 存在且非空。
2. **镜像与硬件检查**：
   - 确认使用现网同款 `SGLang 0.5.18+dtk2604` 镜像，确认容器预置 EP/DeepEP/DSpark 环境变量完整。
   - 执行 `hy-smi` 确认目标 4 张卡无残留进程与告警，避开 `HG-234` 的 `HCU[6]`。
3. **K8s 发布防死锁**：
   - **严禁使用 `RollingUpdate (maxSurge=1)`**；采用独立 Deployment 或先摘流后使用 `strategy.type: Recreate`（或 `scale=0 → 改参 → scale=1`）。
   - 若替换既有工作负载，先备份 YAML：
     ```bash
     kubectl -n <NS> get <KIND>/<NAME> -o yaml > /tmp/1221b_backup_$(date +%Y%m%d_%H%M).yaml
     ```
4. **冷启动保护**：`mem=0.85 + b=3 + bs=64` 实测冷启动约 `4.5 分钟`（Graph 捕获 `150s`），`startupProbe` 必须 `≥ 10 分钟`。

## 4. 生产部署清单（Step 2）

### 4.1 关键环境变量（完整保留镜像 36 项预置变量）

| 环境变量 | 取值 | 说明 |
| --- | :---: | --- |
| `PYTORCH_HIP_ALLOC_CONF` | `expandable_segments:True` | 缓解 HIP 显存碎片 |
| `NCCL_IB_DISABLE` | `1` | 单机护航片间 XGMI |
| `SGLANG_RAGGED_VERIFY_MODE` | `static` | DSpark 静态 Ragged Verify 必需项 |
| `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` | `128` | DeepEP 每 Rank 最大分发 Token 上限 |
| `SGLANG_USE_LIGHTOP_EP_{GATHER,MOE_ALIGN,SCATTER}` | `1` | 镜像预置 EP4 算子加速开关，严禁置零 |
| `SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS` | `2` | DSpark 置信度中继滞后步数 |
| `SGLANG_DSPARK_ENABLE_MULTI_STREAM` | `1` | DSpark 多流执行 |
| `SGLANG_DSPARK_FAST_KERNEL` | `1` | DSpark 快速算子路径 |
| `SGLANG_DSPARK_FAST_SAMPLING` | `1` | DSpark 快速采样路径 |
| `SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD` | `1` | DSpark Markov W2 TP 切分优化 |
| `SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA` | `1` | MLA Prefill/Decode 分离路径 |

### 4.2 必须完整保留的 9 项 DP+DeepEP 参数

1. `--enable-dp-attention`
2. `--enable-dp-lm-head`
3. `--load-balance-method total_tokens`
4. `--moe-a2a-backend deepep`
5. `--deepep-mode auto`
6. `--deepep-config /models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8/ep_config.json`
7. `--moe-runner-backend deep_gemm`
8. `--speculative-moe-a2a-backend deepep`
9. `--speculative-moe-runner-backend deep_gemm`

### 4.3 启动脚本（可直接复制）

```bash
#!/usr/bin/env bash
set -euo pipefail

# 1. 保留镜像全部 36 项预置变量（严禁清 EP 变量或 unset SGLANG_RAGGED_VERIFY_MODE）
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK=128
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1

# 2. 参数校验
MODEL_PATH="/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8"
DEEPEP_CONFIG="${MODEL_PATH}/ep_config.json"
DSPARK_BLOCK_SIZE="${DSPARK_BLOCK_SIZE:-3}"      # 默认 3；保守备选 2
MAX_RUNNING="${MAX_RUNNING:-32}"                 # 默认 32 (8/rank)；扩展上限 48 (12/rank)
CUDA_GRAPH_MAX_BS="${CUDA_GRAPH_MAX_BS:-64}"
CHUNKED_PREFILL="${CHUNKED_PREFILL:-16384}"      # DP4 下实效 4096/rank

[[ -s "${DEEPEP_CONFIG}" ]] || { echo "[ERROR] ep_config.json 缺失或为空: ${DEEPEP_CONFIG}" >&2; exit 1; }
if [[ "${DSPARK_BLOCK_SIZE}" -eq 5 ]]; then
  echo "[ERROR] 严禁使用 --speculative-dspark-block-size 5，请显式指定 3 或 2" >&2
  exit 1
fi

PER_RANK_TOKENS=$(( (MAX_RUNNING / 4) * (DSPARK_BLOCK_SIZE + 1) ))
if [[ "${PER_RANK_TOKENS}" -gt "${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK}" ]]; then
  echo "[ERROR] DeepEP 越界: ${PER_RANK_TOKENS} > ${SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK}" >&2
  exit 1
fi

# 3. 启动 SGLang（不传 --schedule-conservativeness，DP-Attn 默认实效 0.3）
exec /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path "${MODEL_PATH}" \
  --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": "true","num_threads": 64}' \
  --trust-remote-code \
  --host 0.0.0.0 \
  --port 8000 \
  --tp-size 4 \
  --dp 4 \
  --ep 4 \
  --enable-dp-attention \
  --enable-dp-lm-head \
  --load-balance-method total_tokens \
  --moe-a2a-backend deepep \
  --deepep-mode auto \
  --deepep-config "${DEEPEP_CONFIG}" \
  --moe-runner-backend deep_gemm \
  --speculative-moe-a2a-backend deepep \
  --speculative-moe-runner-backend deep_gemm \
  --context-length 262144 \
  --kv-cache-dtype fp8_e4m3 \
  --mem-fraction-static 0.85 \
  --chunked-prefill-size "${CHUNKED_PREFILL}" \
  --max-running-requests "${MAX_RUNNING}" \
  --cuda-graph-max-bs "${CUDA_GRAPH_MAX_BS}" \
  --dist-timeout 1800 \
  --watchdog-timeout 600 \
  --reasoning-parser deepseek-v4 \
  --tool-call-parser deepseekv4 \
  --speculative-algorithm DSPARK \
  --speculative-draft-model-path "${MODEL_PATH}" \
  --speculative-dspark-block-size "${DSPARK_BLOCK_SIZE}" \
  --enable-metrics \
  --enable-cache-report \
  --disable-flashinfer-autotune
```

### 4.4 K8s 关键配置片段

与 [1221A §4.3](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md#43-k8s-关键配置片段) 相同：`replicas: 1`、`strategy.type: Recreate`、`Guaranteed QoS`（`requests.memory == limits.memory == 640Gi`，含 `/dev/shm 32Gi`）、`startupProbe` `failureThreshold: 60 × periodSeconds: 10`；AI 网关仅透传 `/v1/*`，屏蔽 `/metrics`、`/get_server_info` 与 `/hicache/*`。

### 4.5 网关接入与 `routed_dp_rank` 容错注入

1. **会话黏性隔离**：将本实例作为独立上游接入 AI 网关，与 [1221A](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) 和线上原版方案 B 并行承接 `>16K~256K` 长程编码流量；同一 `session_id` 全程锁定在同一实例。
2. **Rank 级长文前缀亲和注入与熔断重试**：
   ```python
   import zlib

   if session_id:
       payload["routed_dp_rank"] = zlib.crc32(session_id.encode("utf-8")) % 4

   resp = send_to_1221b(payload)
   if resp.status_code in (400, 409, 503) and "DPRoutingUnavailable" in resp.text:
       payload.pop("routed_dp_rank", None)
       resp = send_to_1221b(payload)
   ```
3. **上线前 `routed_dp_rank` 兼容快检**：
   ```bash
   python3 - <<'PY'
   import json, urllib.request
   URL = "http://<POD_IP>:8000/v1/chat/completions"
   prefix = "code context line\n" * 4000  # >16K tokens
   for i in (1, 2):
       body = {
           "model": "deepseek-v4-flash",
           "messages": [{"role": "user", "content": prefix + f"\nquestion {i}: reply OK"}],
           "max_tokens": 16,
           "temperature": 0,
           "routed_dp_rank": 0,
       }
       req = urllib.request.Request(URL, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
       with urllib.request.urlopen(req, timeout=120) as r:
           d = json.loads(r.read().decode())
       print(f"call#{i} usage={d.get('usage')}")
   PY
   ```
   核验第 2 次响应的 `prompt_tokens_details.cached_tokens` 显著命中；若报错或未命中，则在网关关闭 `routed_dp_rank` 注入。

## 5. 启动核验与冒烟检查（Step 3）

### 5.1 `/get_server_info` 生效值核验

```bash
curl -sS --noproxy '*' --max-time 10 "http://<POD_IP>:8000/get_server_info" | python3 -c "
import sys, json
d = json.load(sys.stdin)
keys = [
  'version','tp_size','dp_size','ep_size','enable_dp_attention','enable_dp_lm_head',
  'load_balance_method','moe_a2a_backend','moe_runner_backend',
  'speculative_moe_a2a_backend','speculative_moe_runner_backend',
  'kv_cache_dtype','mem_fraction_static','enable_mixed_chunk',
  'chunked_prefill_size','max_running_requests',
  'cuda_graph_max_bs_decode','schedule_conservativeness',
  'speculative_algorithm','speculative_dspark_block_size','speculative_num_draft_tokens',
  'max_total_num_tokens'
]
for k in keys:
    print(f'{k}: {d.get(k)!r}')
for i, st in enumerate(d.get('internal_states') or []):
    print(f'rank[{i}] accept_len={st.get(\"avg_spec_accept_length\")} mem={st.get(\"memory_usage\")}')
"
```

**期望值**：
- `dp_size=4`、`ep_size=4`、`enable_dp_attention=True`、`enable_dp_lm_head=True`、`load_balance_method='total_tokens'`；
- `moe_a2a_backend='deepep'`、`moe_runner_backend='deep_gemm'`（主/草稿双侧一致，严禁落回 `'none'` / `'auto'`）；
- `chunked_prefill_size=4096`（`16384 / 4`）、`schedule_conservativeness=0.3`、`enable_mixed_chunk=False`；
- `max_running_requests=32`、`cuda_graph_max_bs_decode=64`、`mem_fraction_static=0.85`；
- `speculative_dspark_block_size=3`、`speculative_num_draft_tokens=4`、`max_total_num_tokens ≈ 3,376,640`。

### 5.2 质量与 4-Rank 接受率均衡核验

1. 使用算术/逻辑及长程代码生成/工具调用请求验证：`content` 非空、`finish_reason == "stop"`、`</think>` 泄漏 `== 0`，无短输出直出盲猜与提前 `stop` 截断。
2. 在线承压 10–15 分钟后复查第 5.1 节 `avg_spec_accept_length`，确认 4 个 DP Rank 接受率均衡。

## 6. 验收通过标准（Step 4）

| 维度 | 通过标准 |
| --- | --- |
| 生效参数 | 9 项 DP+DeepEP 参数全部生效；`chunked_prefill_size=4096`、`mrr=32`、`block_size=3`、`max_bs=64` |
| 长程延迟（`>16K~256K`） | TPOT P50/P95 较线上原版方案 B（`129.3 / 874.8 ms`）显著改善，记录与 1221A 的对比数据 |
| 缓存命中率 | 接入 `routed_dp_rank` 后前缀命中率显著高于线上原版方案 B 的 `74.7%`（目标趋近 `≥ 85%`） |
| 质量与格式 | `</think>` 泄漏 `== 0`、无提前 `stop` 截断、无直出盲猜、4-Rank 接受率均衡 |
| 稳定性与水位 | `num_retracted_reqs == 0`、`error_count == 0`、HBM 峰值 `≤ 90%`、无 `DeepEP` 越界报错 |

## 7. 监控告警、应急回滚与扩量收敛决策

### 7.1 三色监控水位

| 指标 | 绿（正常） | 黄（预警） | 红（立即处置） |
| --- | :---: | :---: | :---: |
| HBM 显存峰值（`hy-smi`） | `≤ 88%` | `88%~92%` | `> 92%` |
| 4-Rank `avg_spec_accept_length` 极差 | `≤ 0.4` | `0.4~0.8` | `> 0.8` |
| `TPOT P95` | `≤ 45 ms` | `45~50 ms` | `> 50 ms` |
| `sglang:num_retracted_reqs` 增量 | `0` | `1~2` | `> 2` |
| `error_count` / 空 `content` | `0` | — | `> 0` |

### 7.2 应急处置与回滚动作

| 异常场景 | 处置动作 |
| --- | --- |
| `b=3` 仍见 4-Rank 接受率失衡或质量异常 | 保持 DP+DeepEP 不变，设置 `DSPARK_BLOCK_SIZE=2` 重启复测 |
| 180K–256K 并发出现 `num_retracted_reqs > 0` 或锁步毛刺 | 追加 `--schedule-conservativeness 3.0`（DP-Attn `×0.3` 后实效 `0.9`），或下调 `MAX_RUNNING=24`（`6/rank`） |
| HBM OOM 或峰值 `> 92%` | 按序降级：`CUDA_GRAPH_MAX_BS=64 → 32` → `mem-fraction-static 0.85 → 0.82` |
| `routed_dp_rank` 触发 `DPRoutingUnavailable` / 400 或未命中 | 网关自动剥离重试；持续异常则关闭注入（零重启回退），保留会话黏性 |
| 启动失败 / 空 `content` | 核对第 4.2 节 9 项 DP+DeepEP 参数；仍异常则网关摘流并 `kubectl -n <NS> rollout undo <KIND>/<NAME>` |

### 7.3 在线对照后扩量与收敛判据

| 对照结论 | 决策动作 |
| --- | --- |
| **1221A 全面领先**（无 `#33614` 异常） | 以 1221A 分批替换线上原版方案 B 作为长程编码主力池，保留部分 1221B 作 `0.5.18` 过渡兜底；待 `0.5.23` 验证通过后统一收敛至 1221A |
| **1221B 持平或反超 1221A**（`TPOT P95 ≤ 45 ms`） | 将 1221B 作为主力扩量（逐步验证 `MAX_RUNNING=32 → 48`），保留 `attn_tp=1` 免疫 `#33614` 与 `13.51M tok` 大 KV 池优势 |
| **两者均未达标** | 维持线上兜底，推进 `T2` 物理标定与 `sglang:0.5.23-dtk26041-hcu` + HiCache L2 验证 |

## 8. 关联文档

- [1221A · DeepSeek-V4-Flash 纯 TP4 + DSpark 生产部署方案](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md)
- [InferBench 部署说明](../../deployment.md)
- [InferBench 架构说明](../../architecture.md)
