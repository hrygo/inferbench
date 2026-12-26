---
name: inferbench-observability
description: 通过 InferBench 控制面查询集群与单节点实时可观测性、单卡 HBM/算力矩阵、多分辨率历史遥测（raw/1m/15m）、脱敏推理进程指纹、实验 15s 滑动窗口进度与告警事件、远程启停节点采样器，并执行集群/服务/拓扑筛选导出（fleet_mirror / unified_bundle）、统一智能导入（/v1/offline/import）、物理隔离离线镜像遥测查询与双快照对比。在压测护航、异常排障、离线镜像导出导入或跨快照对比时使用；不负责生产拓扑图拼接（转 $inferbench-topology）或 handback_v2 本地证据仓入库判分（转 $inferbench-analysis）。
---

# InferBench 全栈可观测性与压测护航

对应 Web UI 的 `overview` / `nodes`（遥测子面板）/ `runs`（进度曲线）/ `activity` 视图，**全部经 Control Plane HTTP API 完成**（本机已安装 CLI 时 `inferbench api` 是等价快捷方式），无需打开浏览器。

> **远程执行（任意 Agent，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL` 与**自己的个人 Token** `INFERBENCH_TOKEN`；请求头带 `X-Cluster-Token: $INFERBENCH_TOKEN`（或 `Authorization: Bearer $INFERBENCH_TOKEN`）与 `X-Actor: dsh_agent`。先 `GET /v1/agent/manifest` 发现 skills 与契约；下文 `inferbench api ...` 仅为本地 CLI 等价快捷方式。查询类端点使用个人 Token；**远程启停节点采样器**会修改共享节点运行态，必须使用**管理员个人 Token（`is_admin=true`）或 `INFERBENCH_CLUSTER_TOKEN`**（普通 `user` 个人 Token 返回 `403`）。

## 1. 核心接口与 CLI 映射

| 动作 | HTTP 端点 | CLI（`inferbench api`，可选） |
|---|---|---|
| 集群可观测总览 | `GET /v1/observability/overview` | `inferbench api obs-overview` |
| 单节点实时观测快照 | `GET /v1/nodes/{node_id}/observability` | `inferbench api node-obs --node-id <id>` |
| 单节点历史遥测查询 | `GET /v1/nodes/{node_id}/telemetry` | `inferbench api node-telemetry --node-id <id> --window 1h --granularity auto` |
| 脱敏推理进程指纹 | `GET /v1/nodes/{node_id}/processes` | `inferbench api node-processes --node-id <id> [--ports 8000]` |
| 统一告警与生命周期事件 | `GET /v1/observability/events` | `inferbench api obs-events [--node-id <id>] [--severity warn\|critical]` |
| 实验/运行滑动窗口遥测 | `GET /v1/runs/{run_id}/telemetry` | `inferbench api run-telemetry --run-id <run_id> --pad-sec 60` |
| 启动/重配节点采样器（管理员） | `POST /v1/nodes/{node_id}/telemetry/sampler/start` | `INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api sampler-start --node-id <id> --interval-sec 5` |
| 停止节点采样器（管理员） | `POST /v1/nodes/{node_id}/telemetry/sampler/stop` | `INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api sampler-stop --node-id <id>` |

## 2. 数据架构与观测口径

- **控制面持久化库**：独立 SQLite WAL 库 `state_dir/telemetry.db`（`auto_vacuum=INCREMENTAL`），含五张表：`node_runtime_snapshot`、`node_telemetry_raw`、`node_telemetry_rollup`（`1m` / `15m`）、`run_progress_samples` 与 `observability_events`。
- **双模式运行进度**：`REMOTE` 与 `LOCAL_AGENT` 双模式下均持久化 15s 滑动窗口指标（`win_rps`、`win_tps`、`win_ttft_p95_ms`、`win_tpot_p95_ms`、`in_flight`），支持 `pad_sec`（`0..3600`）拉取压测前后基线与冷却窗口。
- **单卡明细与脱敏指纹**：`cards` 暴露单卡 HBM/算力与卡间不均衡；`/processes` 只返回脱敏命令行与推理启动参数，绝不泄露 Token/密码。

## 3. 标准无 UI 诊断 SOP

```bash
# 本机 CLI（可选）：
# 1) 集群健康与活跃告警扫描
inferbench api obs-overview
inferbench api obs-events --severity critical --limit 50

# 2) 下钻目标节点单卡矩阵、进程与 6 小时趋势
inferbench api node-obs --node-id <id>
inferbench api node-processes --node-id <id>
inferbench api node-telemetry --node-id <id> --window 6h --granularity auto --limit 240

# 3) 压测复盘（前后各扩展 60s 基线/冷却，可按 stage_seq 过滤）
inferbench api run-telemetry --run-id <run_id> --pad-sec 60 --stage-seq 1

# 4) 动态调整节点后台采样间隔（0.2..60.0s，管理员 Token 经环境变量传递）
INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api sampler-start --node-id <id> --interval-sec 2.0

# 任意 Agent 远程 HTTP 等价写法（个人 Token）：
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/observability/overview"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/observability"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/runs/<run_id>/telemetry?pad_sec=60"

# 采样器写操作（管理员 Token）：
curl -sS -X POST -H "X-Cluster-Token: $INFERBENCH_CLUSTER_TOKEN" -H "Content-Type: application/json" \
  -d '{"interval_sec": 2.0}' "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/telemetry/sampler/start"
```

## 4. 强制红线

- **实时安全熔断与告警**：默认状态下，实时监控归因后的动态 HBM 压力触达 `>= 95%`（`HBM_LIVE_ABORT_PCT`）或 `retracted_delta > 0` 仅各记录一次 `WARN` 事件（`hbm_high_water` / `retracted_warn`）不阻断实验，稳定静态占用不触发高水位告警；仅当阶段 `execution_policy` 显式配置 `hbm_abort_pct`（`70–99.9`）或 `retracted_delta_abort_max`（`>= 0`）时才自动中止。事后验收仍按动态显存归因（`<= 92%`）与三态 `expected_retractions` 判定；严禁在无人工核查的情况下盲目重跑。
- **共享采样器写保护**：`sampler/start` 与 `sampler/stop` 仅接受管理员 Token；普通使用者只读查询即可。
- **只读不侵库**：控制面运行期间禁止直接用 `sqlite3` 打开 `telemetry.db` 写入或锁表。
- **脱敏优先**：汇报进程参数或告警摘要时不得暴露敏感环境变量或凭据。

## 5. 筛选导出、统一智能导入与隔离离线镜像（所有已登录用户）

- **筛选导出与下载**：`POST /v1/fleet-exports/preview`、`POST /v1/fleet-exports?async=true`、`GET /v1/fleet-exports/{export_id}`、`GET /v1/fleet-exports/{export_id}/download`（浏览器短期票据：`POST .../download-ticket` + `GET .../stream?ticket=...`；CLI：`fleet-export-preview` / `fleet-export-create` / `fleet-export-status` / `fleet-export-download`）。
  - 关键参数：`--hbm-threshold`（默认 `85.0`）、`--kv-threshold`（默认 `80.0`）、`--telemetry-preset high_value|long_term_summary|full_window`、`--focus-1m-days`、`--sensitivity-mode internal_raw|redacted`、`--no-linked-experiments`、`--embed-linked-experiments`（`redacted` 模式下禁止内嵌实验包）。
  - **作用域红线**：API 中 `service_ids: []` 语义为“不过滤 = 导出全部有效服务”；若用户在 UI 中取消全部服务勾选，应拦截提示而非静默回退全量导出。
- **统一智能导入**：`POST /v1/offline/import`（CLI：`offline-import --file <path> --conflict-policy skip|error|allow_duplicate`）自动识别 `experiment_snapshot`（`handback_v2`）、`fleet_mirror`（算力/服务/拓扑镜像）与 `unified_bundle`（单文件组合包，镜像重复跳过时仍会导入新关联实验）；专用镜像导入入口为 `POST /v1/offline-snapshots/import`（CLI：`offline-snapshot-import`）。
- **只读镜像分析与双快照对比**：`GET /v1/offline-snapshots`、`GET /v1/offline-snapshots/compare?left=<id>&right=<id>`、`GET/PATCH/DELETE /v1/offline-snapshots/{snapshot_id}`、`overview` / `nodes` / `nodes/{node_id}/observability` / `nodes/{node_id}/telemetry` / `services/{service_id}/telemetry` / `events`（CLI：`offline-snapshots` / `offline-snapshot-compare` / `offline-overview` / `offline-nodes` / `offline-node-observability` / `offline-node-telemetry` / `offline-service-telemetry` / `offline-events`）。导入数据落入物理隔离的 SQLite `mode=ro` `mirror.db`，绝不混入生产表。
- **口径红线**：`offline-node-telemetry` 在 `granularity="auto"` 下优先返回连续聚合（`<= 7d`：`1m → 15m → raw`；`> 7d`：`15m → 1m → raw`），仅放大异常切片时显式传 `granularity=raw`；`retracted_delta_total` 与对比 `retracted_diff` 为 `null` 时表示缺失/不可得（展示 `—`），严禁强转为 `0`。

## 6. 参考速查

- 时间窗口/粒度参数、告警分级与 HBM/KV/retracted 排障决策树：[references/telemetry-and-alerts.md](references/telemetry-and-alerts.md)
- 筛选导出、统一智能导入与隔离离线镜像完整 CLI/API 速查：[references/offline-export-import-and-mirrors.md](references/offline-export-import-and-mirrors.md)
