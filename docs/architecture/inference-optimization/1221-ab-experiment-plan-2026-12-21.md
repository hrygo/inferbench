# 1221 三方对照实验编排记录（Baseline-B vs 1221A vs 1221B）

> **日期**：`2026-12-21` ｜ **目标模型**：`deepseek-v4-flash`（`DeepSeek-V4-Flash-0731-Channel-FP8-w8a8`） ｜ **核心场景**：`>16K~256K` 长程编码 ｜ **对照基线**：线上原版方案 B（`DP4+EP4 + DSpark b=5`）

## 1. 对照组与关联部署文档

| 组别 | 拓扑与投机解码 | 关键参数 | 实验规格文件 | 关联部署方案 |
| --- | --- | --- | --- | --- |
| **Baseline-B** | `DP4+EP4 + DSpark b=5` | `chunk=2048/rank`, `mrr=100`, `bs=16`, `mem=0.80`, 无 `routed_dp_rank` | [`baseline_b_eval.json`](./specs/1221/baseline_b_eval.json) | 线上只读对照基线（实测 `TPOT P50/P95 = 129.3 / 874.8 ms`，命中率 `74.7%`） |
| **1221A** | 纯 `TP4 + DSpark b=2` | `chunk=8192`, `mrr=16`, `bs=64`, `mem=0.85`, L1 KV `~4.06M tok` | [`1221a_eval.json`](./specs/1221/1221a_eval.json) | [1221A 部署方案](./1221a-deepseek-v4-flash-tp4-dspark-deployment-2026-12-21.md) |
| **1221B** | `DP4+EP4 + DSpark b=3` | `chunk=4096/rank`, `mrr=32`（上限 `48`）, `bs=64`, `mem=0.85`, `routed_dp_rank` | [`1221b_eval.json`](./specs/1221/1221b_eval.json) | [1221B 部署方案](./1221b-deepseek-v4-flash-dp4ep4-dspark-deployment-2026-12-21.md) |

## 2. 双轨实验编排说明

- **Track 1（三方严格对称集）**：`env_probe_and_liveness` → `baseline_smoke` → `prefix_cold_warm_pair` → `coding_multiturn_session` → `coding_branching_tree` → `tool_call_structured_gate` → `intel_5d_eval` → `spec_decode_code_edit` → `prefill_decode_interference`。统一锁定 `model="deepseek-v4-flash"`、`seed=42`；`Baseline-B` 最高并发封顶至 `c=12`，避免叠加线上流量触发 `DeepEP` 越界或 `mem=0.80` 驱逐。
- **Track 2（候选组极限与缺陷专项集）**：
  - `1221A`：叠加 `context_length_ladder`（`4K→64K`）与 `heavy_tail_trace_replay`，全程并发封顶 `c ≤ 16`（匹配 `mrr=16`）；生产现场另行执行 `bw1100_bench_parity.py --concurrency 8 --burst-samples 32` 覆盖 `#33614` 跨卡采样同步缺陷。
  - `1221B`：叠加 `context_length_ladder`、`goodput_concurrency_sweep`（扩展至 `c=32`）与 `heavy_tail_trace_replay`，压测后复查 `/get_server_info` 中 4-Rank `avg_spec_accept_length` 极差（绿 `≤ 0.4` / 红 `> 0.8`）。

## 3. 本机 Kubernetes（`inferbench-lab`）一键测试

规格文件默认指向 `inferbench-lab` 仿真集群节点（`NODE-0` / `NODE-1` / `NODE-2`）与 `http://mock-llm:30000`。在本机终端运行：

```bash
# 1. 确保 inferbench-lab 仿真集群已拉起（如尚未部署）
bash deploy/k8s/verify-k8s.sh

# 2. 执行三方对照实验编排演练（--quick 缩减并发与请求数用于快速验证闭环）
bash deploy/k8s/run-1221-ab-k8s.sh --quick
```

脚本会依次在 `inferbench-control` Pod 内完成 `plan` → `run-e2e` → 导出 `handback` 归档 → `analyze` → 三向 `compare`（`1221A vs Baseline-B`、`1221B vs Baseline-B`、`1221B vs 1221A`），产物默认保存在 `var/k8s_1221_run/`。

## 4. 生产现场切换清单

投产前将三份 JSON 中的 `node_id` 与 `target_urls` 替换为真实节点与实例地址：
- `NODE-0` → 线上原版方案 B 对应节点与只读基准 URL；
- `NODE-1` → 1221A 部署节点与 Pod/网关上游 URL；
- `NODE-2` → 1221B 部署节点与已启用 `routed_dp_rank = crc32(session_id) % 4` 的网关上游 URL。

## 5. 收敛决策门禁

| 指标 | 淘汰红线 | 胜出判据 |
| --- | --- | --- |
| `TPOT P95`（`>16K~256K`） | `> 50 ms` | `≤ 45 ms`（显著优于 Baseline-B `874.8 ms`） |
| 热前缀缓存命中率 | `< 75%` | `≥ 85%`（显著优于 Baseline-B `74.7%`） |
| `</think>` 泄漏 / `U+FFFD` / 空 `content` | `> 0` | 严格为 `0` |
| `sglang:num_retracted_reqs` / `error_count` | `> 0` | 严格为 `0` |
| HBM 显存峰值（`hy-smi`） | `> 92%` | `≤ 90%`（绿区 `≤ 88%`） |
| 1221B 4-Rank `avg_spec_accept_length` 极差 | `> 0.8` | `≤ 0.4` |
