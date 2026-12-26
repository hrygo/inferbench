# 筛选导出、统一智能导入与隔离离线镜像速查

本参考文档覆盖 **InferBench 统一离线平台**（筛选导出、智能导入、物理隔离只读 `mirror.db`、双快照对比）的完整**零 CLI 纯 HTTP API** 与本地 CLI 契约及数据口径红线。

## 1. 零 CLI 纯 HTTP 闭环（任意远程 Agent 可直接复用）

仅需配置 `INFERBENCH_CONTROL_URL` 与使用者自己的个人 Token `INFERBENCH_TOKEN`（普通 `user` 与 `admin` 均可执行导出、导入与只读查询；`PATCH`/`DELETE` 仅限导入者本人或管理员）：

```bash
BASE="$INFERBENCH_CONTROL_URL"
AUTH="X-Cluster-Token: $INFERBENCH_TOKEN"

# 1) 预估导出范围与剪枝统计（不落盘打包）
curl -fsS -X POST -H "$AUTH" -H "Content-Type: application/json" \
  -d '{
    "source_cluster": "prod-a",
    "display_name": "Prod A W52",
    "window": "30d",
    "telemetry_preset": "high_value",
    "focus_1m_days": 7,
    "sensitivity_mode": "internal_raw",
    "include_linked_experiments": true,
    "embed_linked_experiments_bundle": true,
    "thresholds": {"hbm_peak_pct": 85.0, "kv_cache_pct": 80.0}
  }' "$BASE/v1/fleet-exports/preview"

# 2) 创建异步导出任务、轮询完成并流式下载归档
curl -fsS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" -H "Content-Type: application/json" \
  -d '{"source_cluster":"prod-a","display_name":"Prod A W52","window":"30d","telemetry_preset":"high_value","sensitivity_mode":"internal_raw","embed_linked_experiments_bundle":true}' \
  "$BASE/v1/fleet-exports?async=true"
curl -fsS -H "$AUTH" "$BASE/v1/fleet-exports/<export_id>"
curl -fsS -H "$AUTH" -o ./fleet_mirror.tar.gz "$BASE/v1/fleet-exports/<export_id>/download"

# 3) 统一智能导入（必须用 --data-binary 发送原始字节流，严禁用 multipart -F）
curl -fsS -X POST -H "$AUTH" -H "X-Actor: dsh_agent" \
  -H "X-Filename: fleet_mirror.tar.gz" -H "Content-Type: application/octet-stream" \
  --data-binary @./fleet_mirror.tar.gz \
  "$BASE/v1/offline/import?filename=fleet_mirror.tar.gz&conflict_policy=skip"

# 4) 隔离只读分析、关联实验与双快照对比
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/overview"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/nodes"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/nodes/<nid>/telemetry?window=all&granularity=auto&limit=360"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/services"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/services/<svc_id>/telemetry?window=all&granularity=auto"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/topology/global"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/topology/changes?limit=50"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/events?severity=warn&limit=100"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/<sid>/linked-experiments?service_id=<svc_id>"
curl -fsS -H "$AUTH" "$BASE/v1/offline-snapshots/compare?left=<sid_left>&right=<sid_right>"

# 5) 更新备注或删除离线镜像（仅导入者本人或管理员，不影响生产表）
curl -fsS -X PATCH -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"display_name":"Prod A W52 基线","notes":"升级前基线"}' \
  "$BASE/v1/offline-snapshots/<sid>"
curl -fsS -X DELETE -H "$AUTH" -H "X-Actor: dsh_agent" \
  "$BASE/v1/offline-snapshots/<sid>"
```

> **浏览器短期下载票据**：Web UI 下载场景先 `POST /v1/fleet-exports/{export_id}/download-ticket` 获取一次性票据，再访问 `GET /v1/fleet-exports/{export_id}/stream?ticket=<ticket>`；远程 Agent 直接调用 `GET /v1/fleet-exports/{export_id}/download` 即可。

## 2. 本机 CLI 等价命令（可选快捷方式）

```bash
# 1) 预估并导出
inferbench api fleet-export-preview \
  --source-cluster prod-a --display-name "Prod A W52" \
  --window 30d --telemetry-preset high_value --focus-1m-days 7 \
  --sensitivity-mode internal_raw --hbm-threshold 85 --kv-threshold 80 \
  --embed-linked-experiments
inferbench api fleet-export-create \
  --source-cluster prod-a --display-name "Prod A W52" \
  --window 30d --telemetry-preset high_value \
  --sensitivity-mode internal_raw --hbm-threshold 85 --kv-threshold 80 \
  --embed-linked-experiments
inferbench api fleet-export-status --export-id <export_id>
inferbench api fleet-export-download --export-id <export_id> --output ./fleet_mirror.tar.gz

# 2) 统一智能导入
inferbench api offline-import --file ./fleet_mirror.tar.gz --conflict-policy skip

# 3) 隔离只读分析与双快照对比
inferbench api offline-snapshots
inferbench api offline-overview --snapshot-id <sid>
inferbench api offline-nodes --snapshot-id <sid>
inferbench api offline-node-telemetry --snapshot-id <sid> --node-id <nid> --window all --granularity auto --limit 360
inferbench api offline-services --snapshot-id <sid>
inferbench api offline-service-telemetry --snapshot-id <sid> --service-id <svc_id> --window all --granularity auto
inferbench api offline-topology-global --snapshot-id <sid>
inferbench api offline-topology-changes --snapshot-id <sid> --limit 50
inferbench api offline-events --snapshot-id <sid> --severity warn --limit 100
inferbench api offline-linked-experiments --snapshot-id <sid> --service-id <svc_id>
inferbench api offline-snapshot-compare --left <sid_left> --right <sid_right>
```

## 3. 导出参数与作用域说明

| CLI 参数 | JSON 字段 | 默认值 | 说明 |
|---|---|---|---|
| `--source-cluster` | `source_cluster` | `production` | 来源集群标识 |
| `--display-name` | `display_name` | `""` | 离线镜像展示名 |
| `--node-ids` | `node_ids` | `[]` | 逗号分隔；为空表示不按节点过滤（导出范围内全部节点） |
| `--vendors` | `vendors` | `[]` | 逗号分隔厂商过滤 |
| `--include-offline-nodes` | `include_offline_nodes` | `false` | 是否包含无活跃遥测的离线节点 |
| `--service-ids` | `service_ids` | `[]` | 逗号分隔；API 中空列表语义为「不过滤 = 全部有效服务」 |
| `--models` | `models` | `[]` | 逗号分隔模型名过滤 |
| `--include-stale-services` | `include_stale_services` | `false` | 是否包含 `stale` / `archived` 服务 |
| `--window` / `--since` / `--until` | `window` / `since` / `until` | `30d` | 导出时间窗口 |
| `--telemetry-preset` | `telemetry_preset` | `high_value` | `high_value`（15m + 近期 1m + 异常 5s 切片）/ `long_term_summary`（仅聚合）/ `full_window`（全窗口 1m + 15m） |
| `--focus-1m-days` | `focus_1m_days` | `7` | `high_value` 预设下保留 `1m` 桶的尾部天数 |
| `--hbm-threshold` | `thresholds.hbm_peak_pct` | `85.0` | 高价值异常窗口 HBM 峰值触发阈值（%） |
| `--kv-threshold` | `thresholds.kv_cache_pct` | `80.0` | 高价值异常窗口 KV Cache 触发阈值（%） |
| `--sensitivity-mode` | `sensitivity_mode` | `internal_raw` | `internal_raw`（保留真实 IP，强制剥离凭据）/ `redacted`（匿名脱敏节点与 IP） |
| `--no-linked-experiments` | `include_linked_experiments` | `true`（未传时） | 排除关联实验摘要 |
| `--embed-linked-experiments` | `embed_linked_experiments_bundle` | `false` | 在归档内嵌关联实验完整包，形成 `unified_bundle` 单文件组合包（`redacted` 模式下禁用） |

## 4. 智能导入识别与冲突策略

`POST /v1/offline/import` 依据归档内 `archive_header.json`（首个 tar 成员）或 `manifest.json` 自动识别三类归档：

| `bundle_kind` | 内容 | 导入行为 |
|---|---|---|
| `experiment_snapshot` | 实验/Run 快照（`handback_v2`） | 导入实验记录表，可通过实验视图或 `inferbench-analysis` 分析 |
| `fleet_mirror` | 算力/服务/拓扑离线镜像 | 导入物理隔离只读 `mirror.db`，绝不写入生产运行态表 |
| `unified_bundle` | 算力镜像 + 内嵌关联实验组合包 | 双向导入隔离镜像与关联实验；若镜像 SHA-256 已存在且 `conflict_policy=skip`，跳过重复镜像但仍按去重策略导入关联实验 |

`conflict_policy` 取值：`skip`（默认，同 SHA-256 跳过）、`error`（返回 `409` 冲突错误）、`allow_duplicate`（允许并存多份镜像）。

## 5. 数据口径与隔离红线

- **物理隔离与引擎级只读**：离线镜像存储在独立目录的 `mirror.db`，Control Plane 仅以 SQLite `mode=ro` 打开查询；更新备注/名称（`PATCH`）与删除（`DELETE`）仅作用于离线目录元数据，不影响生产节点与服务。
- **自动粒度优先连续聚合**：`offline-node-telemetry` 在 `granularity="auto"` 下对 `<= 7d` 窗口优先返回 `("1m", "15m", "raw")`，对 `> 7d` 优先返回 `("15m", "1m", "raw")`，防止短窗口概览误命中稀疏 `raw` 异常切片而画出失真折线；仅在需要放大异常切片时显式传 `granularity=raw`。
- **缺失口径保留 `null`**：`raw`-only 快照或缺少 `retracted_sum` 的对比项中，`retracted_delta_total` / `retracted_delta_left` / `retracted_delta_right` / `retracted_diff` 为 `null`，前端/汇报必须展示为 `—`，禁止强转为 `0`。
- **预览剪枝口径一致**：预览与真实打包共用同一套服务/节点/虚假实例/噪音容器/空桶剪枝规则；`high_value` 预览在存在 `1m` 数据时不再重复扫描 `15m` 异常阈值。
- **脱敏边界**：`redacted` 模式下严禁内嵌关联实验包，以防泄露真实节点 ID 或 IP；`internal_raw` 仍强制剥离 Token、密码与 API Key。
