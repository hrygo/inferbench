# 1221A · DeepSeek-V4-Flash 纯 TP4 + DSpark 生产部署方案

> **文档编号**：`1221A` ｜ **适用场景**：`>16K~256K` 长程编码 ｜ **部署规模**：1 个实例（4 张海光 BW1100 独占整卡），与线上原版 DeepSeek 实例（`DP4+EP4 + DSpark b=5`）及 [1221B 实例](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md) 并行对照 ｜ **适用引擎**：`SGLang 0.5.18+dtk2604`

## 1. 方案概览

| 维度 | 生产配置 | 关键说明 |
| --- | --- | --- |
| **模型与权重** | `DeepSeek-V4-Flash-0731-Channel-FP8-w8a8` | 本地 NVMe 路径 `/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8` |
| **对外模型名** | `deepseek-v4-flash` | `--served-model-name deepseek-v4-flash` |
| **硬件与隔离** | 海光 BW1100 × 4 卡（独占整卡） | 绑定同一 NUMA 节点（卡 0–3 或卡 4–7），避开故障/待拷机卡（如 `HG-234` 的 `HCU[6]`） |
| **引擎与拓扑** | `SGLang 0.5.18+dtk2604` · 纯 `TP=4` | `DP=1, EP=1`，关闭 DP Attention / DeepEP |
| **投机解码** | `DSPARK` · `block_size=2`（`draft=3`） | 显式锁定 `2`，严禁省略回落默认值 `5` |
| **上下文与 KV 精度** | `262144`（256K）· 显式 `fp8_e4m3` | 实测 L1 KV 容量约 `4,059,136 tokens`（`34.78 GiB/卡`） |
| **并发与图捕获** | `max_running=16` · `cuda_graph_max_bs=64` | 覆盖 `16 × (2+1) = 48` 验证槽位，避免并发 `>5` 回退 Eager |
| **分块与显存水位** | `chunked_prefill_size=8192` · `mem_fraction_static=0.85` | `enable_mixed_chunk=false`，`schedule_conservativeness=1.0` |
| **对话模板与解析** | `chat_template=null` · `reasoning_parser=deepseek-v4` · `tool_call_parser=deepseekv4` | 通过上线双探针核验思考内容分离行为 |
| **运行时保护** | `dist_timeout=1800` · `watchdog_timeout=600` | K8s `startupProbe ≥ 10 分钟`，发布策略 `Recreate` |

## 2. 架构与路由拓扑

```mermaid
flowchart TB
    GW["AI Gateway（SEC-01：仅放行 /v1/*）<br/>按 Session Sticky 独立分配 >16K~256K 会话<br/>同一多轮会话全程锁定同一实例"]

    subgraph A["1221A 实例（1 个 / 4 卡 · 纯 TP4）"]
        A1["SGLang 0.5.18 · TP4 + DSpark b=2<br/>mrr=16 / bs=64 / chunk=8192 / mem=0.85<br/>L1 RadixCache: ~4.06M tok"]
    end

    subgraph B["1221B 实例（1 个 / 4 卡 · DP4+EP4）"]
        B1["SGLang 0.5.18 · DP4+EP4 + DSpark b=3<br/>routed_dp_rank = hash(session_id) % 4<br/>mrr=32 (8/rank) / bs=64 / chunk=16384 / mem=0.85"]
    end

    subgraph BASE["线上原版方案 B（只读对照基线）"]
        O1["DP4+EP4 + DSpark b=5<br/>chunk=2048/rank / bs=16 / mrr=100"]
    end

    GW -->|"对照组 A（固定会话）"| A1
    GW -->|"对照组 B（固定会话 + Rank 亲和）"| B1
    GW -->|"基线组（固定会话）"| O1
```

### 核心设计约束

1. **图捕获预算对齐**：DSpark 验证步按 `max_running_requests × (block_size + 1)` 占用槽位；设置 `--cuda-graph-max-bs 64` 可完整覆盖 `b=2`（`48`）及后续 `b=3`（`64`），捕获显存仅约 `0.81 GiB/卡`。
2. **显存与并发安全边界**：`--mem-fraction-static 0.85` 配合 `--max-running-requests 16` 匹配 `180K` 长上下文安全并发上限，避免触发 KV 驱逐抢占或 HBM 越线（红线 `92%`）。
3. **环境变量精确边界**：完整继承容器镜像预置的海光 DTK/AITER/LightOp/FlashMLA/DSpark 算子变量；**`SGLANG_RAGGED_VERIFY_MODE=static` 为 DSpark 静态验证必需项，严禁 `unset`**；仅清理纯 TP4 无关的 3 项 EP 算子开关与 DeepEP 分发上限变量。
4. **MLA 调度兼容**：保持 `enable_mixed_chunk=false`，避免与 `SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1` 产生路径冲突。
5. **版本风险边界**：`SGLang 0.5.18` 纯 TP4（`attn_tp=4`）开启 DSpark 存在上游 `#33614` 跨卡采样同步缺陷风险，部署期间须开启乱码/重启监控并保留第 7 节纯 TP4 无 DSpark 回退预案。

## 3. 部署前检查（Step 1）

1. **镜像与权重校验**：确认使用现网同款 `SGLang 0.5.18+dtk2604` 镜像，确认 `/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8` 已预置在本地 NVMe。
2. **算力卡与宿主机检查**：
   - 执行 `hy-smi` 确认目标 4 张卡无残留进程与硬件告警，避开 `HG-234` 的 `HCU[6]`。
   - 确认宿主机 `vm.swappiness=1` 且可用内存充足；单机多实例部署时锁定同一 NUMA 节点。
3. **K8s 发布防死锁**：
   - **严禁使用 `RollingUpdate (maxSurge=1)`**（单机无多余空闲卡会导致 `Pending: Insufficient DCU`）。
   - 采用独立 Deployment 或先摘流后使用 `strategy.type: Recreate`（或 `scale=0 → 改参 → scale=1`）。
   - 若涉及替换既有工作负载，先备份 YAML：
     ```bash
     kubectl -n <NS> get <KIND>/<NAME> -o yaml > /tmp/1221a_backup_$(date +%Y%m%d_%H%M).yaml
     ```
4. **冷启动保护**：权重加载与 `bs=64` CUDA Graph 捕获耗时约 `4.5~8 分钟`，`startupProbe` 必须 `≥ 10 分钟`。

## 4. 生产部署清单（Step 2）

### 4.1 环境变量表

| 环境变量 | 取值 / 动作 | 说明 |
| --- | :---: | --- |
| `PYTORCH_HIP_ALLOC_CONF` | `expandable_segments:True` | 缓解 HIP 显存碎片 |
| `NCCL_IB_DISABLE` | `1` | 单机 TP4 护航片间 XGMI |
| `SGLANG_RAGGED_VERIFY_MODE` | `static` | **DSpark 必需项，严禁 `unset`** |
| `SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA` | `1` | DeepSeek-V4 MLA Prefill/Decode 分离路径 |
| `SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS` | `2` | DSpark 置信度中继滞后步数 |
| `SGLANG_DSPARK_ENABLE_MULTI_STREAM` | `1` | DSpark 多流执行 |
| `SGLANG_DSPARK_FAST_KERNEL` | `1` | DSpark 快速算子路径 |
| `SGLANG_DSPARK_FAST_SAMPLING` | `1` | DSpark 快速采样路径 |
| `SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD` | `1` | DSpark Markov W2 TP 切分优化 |
| `SGLANG_USE_LIGHTOP_EP_GATHER` | `0` | 清理纯 TP4 无关的 EP 开关 |
| `SGLANG_USE_LIGHTOP_EP_MOE_ALIGN` | `0` | 清理纯 TP4 无关的 EP 开关 |
| `SGLANG_USE_LIGHTOP_EP_SCATTER` | `0` | 清理纯 TP4 无关的 EP 开关 |
| `SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK` | `unset` | 清除 DeepEP 分发上限残留 |

> 其余镜像预置的海光 DTK/AITER/LightOp/FlashMLA 算子变量保持原样继承，勿删减。

### 4.2 启动脚本（可直接复制）

```bash
#!/usr/bin/env bash
set -euo pipefail

# 1. 环境变量（保留镜像预置算子变量与 RAGGED_VERIFY_MODE=static，仅清理 3 项 EP + DeepEP 变量）
export PYTORCH_HIP_ALLOC_CONF=expandable_segments:True
export NCCL_IB_DISABLE=1
export SGLANG_DSV4_SPLIT_PREFILL_DECODE_MLA=1

export SGLANG_RAGGED_VERIFY_MODE=static
export SGLANG_DSPARK_CONFIDENCE_RELAY_LAG_STEPS=2
export SGLANG_DSPARK_ENABLE_MULTI_STREAM=1
export SGLANG_DSPARK_FAST_KERNEL=1
export SGLANG_DSPARK_FAST_SAMPLING=1
export SGLANG_DSPARK_OPT_MARKOV_W2_TP_SHARD=1

export SGLANG_USE_LIGHTOP_EP_GATHER=0
export SGLANG_USE_LIGHTOP_EP_MOE_ALIGN=0
export SGLANG_USE_LIGHTOP_EP_SCATTER=0
unset SGLANG_DEEPEP_NUM_MAX_DISPATCH_TOKENS_PER_RANK || true

# 2. 启动参数
MODEL_PATH="/models_local/DeepSeek-V4-Flash-0731-Channel-FP8-w8a8"
MAX_RUNNING="${MAX_RUNNING:-16}"
CUDA_GRAPH_MAX_BS="${CUDA_GRAPH_MAX_BS:-64}"

exec /usr/bin/python3 /usr/local/bin/sglang serve \
  --model-path "${MODEL_PATH}" \
  --served-model-name deepseek-v4-flash \
  --model-loader-extra-config '{"enable_multithread_load": "true","num_threads": 64}' \
  --trust-remote-code \
  --host 0.0.0.0 \
  --port 8000 \
  --tp-size 4 \
  --context-length 262144 \
  --kv-cache-dtype fp8_e4m3 \
  --mem-fraction-static 0.85 \
  --chunked-prefill-size 8192 \
  --max-running-requests "${MAX_RUNNING}" \
  --cuda-graph-max-bs "${CUDA_GRAPH_MAX_BS}" \
  --schedule-conservativeness 1.0 \
  --dist-timeout 1800 \
  --watchdog-timeout 600 \
  --reasoning-parser deepseek-v4 \
  --tool-call-parser deepseekv4 \
  --speculative-algorithm DSPARK \
  --speculative-draft-model-path "${MODEL_PATH}" \
  --speculative-dspark-block-size 2 \
  --enable-metrics \
  --enable-cache-report \
  --disable-flashinfer-autotune
```

### 4.3 K8s 关键配置片段

```yaml
spec:
  replicas: 1
  strategy:
    type: Recreate # 严禁 RollingUpdate (maxSurge=1)
  template:
    spec:
      containers:
        - name: sglang-1221a
          resources:
            requests:
              memory: "640Gi"
              # 按平台插件资源名声明 4 张海光 BW1100 独占整卡
            limits:
              memory: "640Gi" # Guaranteed QoS，含 /dev/shm 32Gi
          volumeMounts:
            - name: models-local
              mountPath: /models_local
              readOnly: true
            - name: dshm
              mountPath: /dev/shm
          startupProbe:
            httpGet:
              path: /health
              port: 8000
            periodSeconds: 10
            failureThreshold: 60 # ≥10 分钟冷启保护
      volumes:
        - name: models-local
          hostPath:
            path: /models_local
            type: Directory
        - name: dshm
          emptyDir:
            medium: Memory
            sizeLimit: 32Gi
```

### 4.4 网关接入规则

- **安全白名单**：AI 网关仅对外透传 `/v1/*`，屏蔽 `/metrics`、`/get_server_info` 与 `/hicache/*`。
- **会话黏性隔离**：将本实例作为独立上游接入 AI 网关，导入 `>16K~256K` 长程编码流量；同一 `session_id` 全程锁定在同一实例，严禁在 1221A、1221B 与线上原版方案 B 之间漂移。
- **对比指标采集**：按上游维度分别记录请求数、`TTFT`、`TPOT`、取消/超时次数、`finish_reason`、输入/输出 Token 与 `prompt_cache_hit_rate`。
- **后续多实例扩展**：当同一组扩至 2 实例时，前置 `sgl-router --policy cache_aware` 并按 NUMA 0 / NUMA 1 硬绑定。

## 5. 启动核验与冒烟检查（Step 3）

### 5.1 `/get_server_info` 生效值核验

```bash
curl -sS --noproxy '*' --max-time 10 "http://<POD_IP>:8000/get_server_info" | python3 -c "
import sys, json
d = json.load(sys.stdin)
keys = [
  'version','tp_size','dp_size','ep_size','chat_template','enable_mixed_chunk',
  'reasoning_parser','tool_call_parser','kv_cache_dtype',
  'mem_fraction_static','chunked_prefill_size','max_running_requests',
  'cuda_graph_max_bs_decode','schedule_conservativeness',
  'speculative_algorithm','speculative_dspark_block_size','speculative_num_draft_tokens',
  'max_total_num_tokens'
]
for k in keys:
    print(f'{k}: {d.get(k)!r}')
"
```

**期望值**：`tp_size=4`、`dp_size=1`、`ep_size=1`、`chat_template=None`、`enable_mixed_chunk=False`、`kv_cache_dtype='fp8_e4m3'`、`mem_fraction_static=0.85`、`chunked_prefill_size=8192`、`max_running_requests=16`、`cuda_graph_max_bs_decode=64`、`speculative_dspark_block_size=2`、`speculative_num_draft_tokens=3`。

### 5.2 功能与思考分离双探针

```bash
python3 - <<'PY'
import json, urllib.request

URL = "http://<POD_IP>:8000/v1/chat/completions"

def call(extra=None):
    body = {
        "model": "deepseek-v4-flash",
        "messages": [{"role": "user", "content": "计算 123 * 45 + 678，只输出最终结果"}],
        "max_tokens": 512,
        "temperature": 0,
    }
    if extra:
        body.update(extra)
    req = urllib.request.Request(
        URL,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))

# 探针 1：默认请求存活硬断言
r1 = call()
c1, m1 = r1["choices"][0], r1["choices"][0]["message"]
ct1, rc1 = m1.get("content") or "", m1.get("reasoning_content") or ""
assert len(ct1.strip()) > 0, f"content 为空: {m1}"
assert c1.get("finish_reason") == "stop", f"异常 finish_reason: {c1.get('finish_reason')}"
print("[PROBE-1 PASS] default | rc_len=", len(rc1), "| leak=", ("</think>" in ct1), "| ct=", repr(ct1[:80]))

# 探针 2：显式 thinking=true 观测思考分离（若 rc_len>0 且 leak=False，可在网关层统一补参）
r2 = call({"chat_template_kwargs": {"thinking": True}})
c2, m2 = r2["choices"][0], r2["choices"][0]["message"]
ct2, rc2 = m2.get("content") or "", m2.get("reasoning_content") or ""
print("[PROBE-2 OBS] thinking=true | finish=", c2.get("finish_reason"), "| rc_len=", len(rc2), "| leak=", ("</think>" in ct2), "| ct=", repr(ct2[:80]))
PY
```

### 5.3 一致性与并发采样探针

```bash
python3 scripts/inference/bw1100_bench_parity.py --mode parity \
  --url http://<BASE_URL> \
  --candidate-url http://<POD_IP>:8000 \
  --concurrency 8 --burst-samples 32
```

## 6. 验收通过标准（Step 4）

| 维度 | 通过标准 |
| --- | --- |
| 生效参数 | `/get_server_info` 与第 5.1 节期望值一致 |
| 功能与格式 | 探针 1 `content` 非空且 `finish_reason == "stop"`；记录探针 2 思考分离与 `</think>` 泄漏情况 |
| 长程延迟（`>16K~256K`） | `TPOT P95 ≤ 45 ms`，TTFT/TPOT 显著优于线上原版方案 B |
| 缓存与取消率 | 热前缀缓存命中率 `≥ 85%`，客户端取消/超时率较线上原版方案 B 下降 |
| 稳定性与水位 | `num_retracted_reqs == 0`、`error_count == 0`、HBM 峰值 `≤ 90%`、32 路 `temp=1.0` 零乱码零死锁 |

## 7. 监控告警与应急回滚

### 7.1 三色监控水位

| 指标 | 绿（正常） | 黄（预警） | 红（立即处置） |
| --- | :---: | :---: | :---: |
| HBM 显存峰值（`hy-smi`） | `≤ 88%` | `88%~92%` | `> 92%` |
| 宿主机内存占用 | `≤ 70%` | `70%~85%` | `> 85%` |
| `sglang:num_retracted_reqs` 增量 | `0` | `1~2` | `> 2` |
| `TPOT P95` | `≤ 45 ms` | `45~50 ms` | `> 50 ms` |
| `U+FFFD` 乱码 / 空 `content` 率 | `0%` | — | `> 0%` |
| 前缀缓存命中率 | `≥ 85%` | `75%~85%` | `< 75%` |

### 7.2 应急处置与回滚动作

| 异常场景 | 处置动作 |
| --- | --- |
| `U+FFFD` 乱码 / `watchdog` 重启 / 并发挂死（`#33614`） | 立即网关摘流并切回线上原版方案 B 或 1221B；如需保留 TP4，移除全部 `--speculative-*`、5 个 `SGLANG_DSPARK_*` 及 `SGLANG_RAGGED_VERIFY_MODE` 回退纯 TP4 无 DSpark |
| 探针 1 空 `content` / 启动异常 | 核对 `SGLANG_RAGGED_VERIFY_MODE=static` 是否保留及 3 项 EP 变量是否置零；仍异常则回退备份 YAML 或下线实例 |
| HBM OOM 或峰值 `> 92%` | 按序降级：`--cuda-graph-max-bs 64 → 32` → `--schedule-conservativeness 1.0 → 1.2` → `--mem-fraction-static 0.85 → 0.82` |
| 延迟劣化或 `startupProbe` 超时 | 立即网关摘流并执行 `kubectl -n <NS> rollout undo <KIND>/<NAME>` |

## 8. 后续升级参考（`SGLang 0.5.23` + HiCache L2）

待海光交付 `sglang:0.5.23-dtk26041-hcu`（含 `#33614` 修复，不动宿主机驱动）并确认 `dspark_tp.py` 支持 `tp_size=4` 后：
1. `--speculative-dspark-block-size` 由 `2` 调至 `3`（严禁省略回落 `5`），`--cuda-graph-max-bs` 维持 `64`（若后续扩至 `mrr=24` 则同步升至 `96`）；
2. 完成 MLA KV 复制倍数、PCIe 带宽与 `iommu=pt` 标定后，可灰度叠加 `--enable-hierarchical-cache --hicache-size 128 --hicache-mem-layout page_first --hicache-write-policy write_through_selective`（严禁 `--hicache-ratio 2` 与废弃 `layout_hcu`）。

## 9. 关联文档

- [1221B · DeepSeek-V4-Flash DP4+EP4 + DSpark 生产部署方案](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md)
- [InferBench 部署说明](../../deployment.md)
- [InferBench 架构说明](../../architecture.md)
