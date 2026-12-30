---
name: inferbench-observability
description: InferBench 全栈可观测性与统一离线镜像：查询实时总览、单卡矩阵、降采样遥测、滑窗进度与告警，启停采样器，并执行 `inferbench.mirror.v2` 导出、Upload-Once 导入与双快照对比；生产拓扑转 `$inferbench-topology`，证据入仓判分转 `$inferbench-analysis`。
---

# InferBench 全栈可观测性与压测护航

对应 Web UI 的 `overview` / `nodes`（遥测子面板）/ `runs`（进度曲线）/ `activity` 视图及 `#offline` 镜像分析能力，**全部经 Control Plane HTTP API 完成**（统一以 `tool_contract.json` 为契约），无需打开浏览器。

> **远程执行（任意 Agent，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL` 与**自己的个人 Token** `INFERBENCH_TOKEN`；请求头带 `X-Cluster-Token: $INFERBENCH_TOKEN`（或 `Authorization: Bearer $INFERBENCH_TOKEN`）与 `X-Actor: dsh_agent`。先 `GET /v1/agent/manifest` 发现 skills 与契约。查询类端点使用个人 Token；**远程启停节点采样器**会修改共享节点运行态，必须使用**管理员个人 Token（`is_admin=true`）或 `INFERBENCH_CLUSTER_TOKEN`**（普通 `user` 个人 Token 返回 `403`）。

## 1. 核心 HTTP API（单真源）

| 动作 | HTTP 端点 | 权限 |
|---|---|---|
| 集群可观测总览 | `GET /v1/observability/overview` | 个人 Token |
| 单节点实时观测快照 | `GET /v1/nodes/{node_id}/observability` | 个人 Token |
| 单节点历史遥测查询 | `GET /v1/nodes/{node_id}/telemetry?window=1h&granularity=auto` | 个人 Token |
| 脱敏推理进程指纹 | `GET /v1/nodes/{node_id}/processes` | 个人 Token |
| 统一告警与生命周期事件 | `GET /v1/observability/events` | 个人 Token |
| 实验/运行滑动窗口遥测 | `GET /v1/runs/{run_id}/telemetry?pad_sec=60` | 个人 Token |
| 启动/重配节点采样器 | `POST /v1/nodes/{node_id}/telemetry/sampler/start` | 管理员 Token |
| 停止节点采样器 | `POST /v1/nodes/{node_id}/telemetry/sampler/stop` | 管理员 Token |

> 全部参数与请求/响应 schema 见包内 `tool_contract.json`。

## 2. 数据架构与观测口径

- **控制面持久化库**：独立 SQLite WAL 库 `state_dir/telemetry.db`（`auto_vacuum=INCREMENTAL`），含五张表：`node_runtime_snapshot`、`node_telemetry_raw`、`node_telemetry_rollup`（`1m` / `15m`）、`run_progress_samples` 与 `observability_events`。
- **节点双感知自适应采样**：Node Agent 后台采样器默认采用 **`5.0s` 活跃 / `15.0s` 空闲**双感知切频（存在活跃租约、本地压测任务或引擎 `engine_running_requests > 0` / `engine_queue_depth > 0` 时维持 `5s` 高保真采样，连续 3 拍零租约零在途请求后降频至 `15s`，`acquire_lease` / `start_local_bench` 即时唤醒休眠）；`sampler/start` 显式传入 `interval_sec`（未传 `idle_interval_sec`）或 `idle_interval_sec=0` 时锁定 `fixed` 固定频率，`sampler_status` 暴露 `mode`（`active`/`idle`/`fixed`）与 `effective_interval_sec`。
- **双模式运行进度**：`REMOTE` 与 `LOCAL_AGENT` 双模式下均持久化 15s 滑动窗口指标（`win_rps`、`win_tps`、`win_ttft_p95_ms`、`win_tpot_p95_ms`、`in_flight`），支持 `pad_sec`（`0..3600`）拉取压测前后基线与冷却窗口。
- **单卡明细与脱敏指纹**：`cards` 暴露单卡 HBM/算力与卡间不均衡；`/processes` 只返回脱敏命令行与推理启动参数，绝不泄露 Token/密码。

## 3. 标准诊断 SOP（HTTP API）

```bash
# 1) 集群健康与活跃告警扫描
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/observability/overview"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/observability/events?severity=critical&limit=50"

# 2) 下钻目标节点单卡矩阵、进程与 6 小时趋势
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/observability"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/processes"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/telemetry?window=6h&granularity=auto&limit=240"

# 3) 压测复盘（前后各扩展 60s 基线/冷却，可加 stage_seq=1）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/runs/<run_id>/telemetry?pad_sec=60"

# 4) 动态调整节点后台采样间隔（0.2..60.0s，管理员 Token）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" -d '{"interval_sec": 2.0}' \
  "$INFERBENCH_CONTROL_URL/v1/nodes/<id>/telemetry/sampler/start"
```

## 4. 强制红线

- **实时安全熔断与告警**：默认状态下，实时监控归因后的动态 HBM 压力触达 `>= 95%`（`HBM_LIVE_ABORT_PCT`）或 `retracted_delta > 0` 仅各记录一次 `WARN` 事件（`hbm_high_water` / `retracted_warn`）不阻断实验，稳定静态占用不触发高水位告警；仅当阶段 `execution_policy` 显式配置 `hbm_abort_pct`（`70–99.9`）或 `retracted_delta_abort_max`（`>= 0`）时才自动中止。事后验收仍按动态显存归因（`<= 92%`）与三态 `expected_retractions` 判定；严禁在无人工核查的情况下盲目重跑。
- **共享采样器写保护**：`sampler/start` 与 `sampler/stop` 仅接受管理员 Token；普通使用者只读查询即可。
- **只读不侵库**：控制面运行期间禁止直接用 `sqlite3` 打开 `telemetry.db` 写入或锁表。
- **脱敏优先**：汇报进程参数或告警摘要时不得暴露敏感环境变量或凭据。

## 5. 统一离线镜像导出、Upload-Once 导入与只读分析（所有已登录用户）

- **导出**：`POST /v1/mirrors/export`（`dry_run=true` 快速预估；`?async=true` 异步任务）；`GET /v1/mirrors/exports/{export_id}`；`GET /v1/mirrors/exports/{export_id}/download`。支持 `mode=recent_or_all|studies|experiments|cluster_metrics_only`（`studies` 模式传 `study_ids=[...]` 定向导出 Study 与关联臂实验）、`profile=standard|lightweight`、`sensitivity_mode=internal_raw|redacted`、`include_offline_nodes`、`include_stale_services`、`auto_redact`。
- **Upload-Once 导入**：`POST /v1/mirrors/import/stage?filename=...` 单次上传原始字节流并校验（必须 `--data-binary`，不要用 multipart `-F`），或传 `?export_id=<export_id>` 直接一键暂存本机已完成导出（免二次上传），返回 `staged_token` 与四域预检摘要；`POST /v1/mirrors/import/commit` `{staged_token, conflict_policy}` 原子提交；`DELETE /v1/mirrors/import/stage/{token}` 取消暂存。
- **批次与只读分析**：`GET /v1/mirrors/batches`、`GET /v1/mirrors/batches/{batch_id}`、`POST .../activate`、`DELETE .../{batch_id}`（导入者本人或管理员）、`GET .../overview|nodes|services|topology/global|topology/changes|events|linked-experiments`、`GET .../studies`、`GET .../studies/{study_id}`、`GET .../studies/{study_id}/scorecard`（支持 `baseline_arm_ref`/`stage_filter`）、`GET .../nodes/{node_id}/telemetry`、`GET .../services/{service_id}/telemetry`（均支持 `since_ts_ns`/`until_ts_ns`）、`GET .../metrics/instances`（支持 `sort`/`format=csv`）与 `.../series`、`GET /v1/mirrors/compare?left=&right=`。
- **隔离红线**：每批次集群态势、遥测与分实例指标落在独立只读 `mirror.db`（SQLite `mode=ro` 查询），绝不写入生产节点/服务/拓扑/遥测表；导入实验/Study 以 `origin=imported` 只读记录进入台账并关联批次。
- **口径红线**：节点遥测 `granularity=auto` 优先连续聚合（`<=7d`：`1m → 15m → raw`；`>7d`：`15m → 1m → raw`）；缺失 `retracted_delta_total` 与对比差值为 `null` 时展示 `—`，严禁强转 `0`。

## 6. 参考速查

- 时间窗口/粒度参数、告警分级与 HBM/KV/retracted 排障决策树：[references/telemetry-and-alerts.md](references/telemetry-and-alerts.md)
- 筛选导出、统一智能导入与隔离离线镜像完整 CLI/API 速查：[references/offline-export-import-and-mirrors.md](references/offline-export-import-and-mirrors.md)
