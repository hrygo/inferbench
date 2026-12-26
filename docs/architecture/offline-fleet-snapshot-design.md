# 算力节点 / 推理服务 / 拓扑 / 长期指标离线导出与全隔离导入设计

本文档记录 `inferbench.fleet_snapshot.v1` 离线分析镜像的架构、筛选剪枝规则、四层隔离契约与安全边界（面向所有已登录用户 `user` 与 `admin`）。

## 1. 四层彻底隔离架构

导入的离线算力节点、推理服务、集群拓扑与长期运行指标**绝不写入生产表**（`nodes`、`inference_services`、`node_topology_snapshots`、`telemetry.db`），从存储引擎到菜单视图实现四层物理隔离：

1. **存储层**：主库仅增轻量目录表 `offline_snapshots`（迁移 `008_offline_fleet_snapshots.sql`）；每个导入镜像独占 `<state_dir>/offline_snapshots/<snapshot_id>/mirror.db`，所有查询强制通过 `sqlite3.connect("file:...?mode=ro", uri=True)` 打开，从数据库层锁死只读，零锁竞争、零 TTL 误删、支持多集群/多周期并存。
2. **API 层**：独立命名空间，所有响应强制携带 `data_scope: "offline_snapshot"` 与 `readonly: true`：
   - 生产筛选导出：`/v1/fleet-exports/preview`、`/v1/fleet-exports`、`/{export_id}`、`/{export_id}/download`
   - 离线镜像管理与只读查询：`/v1/offline-snapshots/import`、`/`、`/compare`、`/{sid}`、`overview`、`nodes`、`nodes/{nid}/observability`、`nodes/{nid}/telemetry`、`services`、`services/{sid}`、`services/{sid}/telemetry`、`topology/global`、`topology/changes`、`nodes/{nid}/topology`、`events`、`linked-experiments`
3. **菜单与视图层（Web UI 方案 A）**：侧边栏底部独立分组 `离线分析（只读隔离）`，含 4 个独立子菜单（`离线镜像中心`、`离线算力节点`、`离线推理服务`、`离线集群拓扑`）；顶部常驻不可关闭的琥珀色隔离横幅；`app-refresh-scope.js` 在离线视图完全屏蔽生产 SSE 事件；前端使用独立 `state.offline` 命名空间，零生产写按钮。
4. **时间轴语义层**：离线遥测查询以该快照的 `data_max_ts_ns` 为右端点锚定（默认 `window="all"`），避免历史快照按当前系统时间查询出现空白曲线。

## 2. 真源锚定筛选与价值剪枝

导出器绝不直接 dump 底层未过滤快照：
- **拓扑真源**：锚定 `TopologyService.build_global_topology()`（已通过 `is_conforming_topology_instance()` 剔除 Fluent Bit、通用代理、unknown 等虚假监听），并进一步剪枝非推理容器。
- **服务真源**：锚定 `InferenceServiceRegistry.list_services()`，默认仅导 `active`/`degraded`（排除 `stale`/`archived`）。
- **节点真源**：默认仅导在线、时间窗内有遥测或归属有效服务的节点（支持手动勾选微调）。
- **长期指标价值分层（节点 + 推理服务双维度）**：
  - 剔除 `sample_count == 0` 或核心指标全 `NULL` 的空桶；
  - `15m` rollup 全窗口导出；`1m` rollup 在 `high_value` 档位导出最近 `focus_1m_days`（默认 7 天）；
  - **高价值 `5s raw` 切片**：围绕 `HBM >= 85%`、`KV >= 80%`、`Retracted > 0`、采集报错、队列积压、告警事件、拓扑变更及关联实验时间窗前后 ±5 分钟合并为 `highlight_windows.json`，仅导高亮窗内明细；
  - **推理服务级指标衍生**：按服务成员 `(node_id, role, physical_device_indices)` 聚合生成 `service_rollup_{15m,1m}.jsonl.gz` 与末态 `service_telemetry_snapshots.json`（含 `role_breakdown` 与 `attribution_basis`）。

## 3. 敏感度分级与安全护栏

| 模式 | 真实 IP / Hostname / 内网 URL / Node ID | API Key / Token / Password / Private Key / DSN 密码 / raw prompt |
|---|---|---|
| `internal_raw`（默认） | 保留（文件名含 `_INTERNAL_`） | 强制剥离，永不导出 |
| `redacted` | 经 `DeterministicAnonymizer` 稳定映射至 RFC 5737（保持拓扑连通） | 强制剥离，永不导出 |

- 归档 `inferbench.fleet_snapshot.v1` 为流式 `JSON` + `JSONL.GZ` `.tar.gz`，含全文件 SHA-256 校验；导入拒绝路径穿越、绝对路径、符号链接/设备文件、超大成员与篡改摘要。
- 全量导出、导入与删除操作写入 `audit_events` 审计日志。

## 4. 关键模块落点

- 领域与端口：`inferbench/domain/fleet_snapshot.py`、`inferbench/ports/fleet_snapshot.py`
- 存储与对比：`inferbench/adapters/storage/migrations/008_offline_fleet_snapshots.sql`、`offline_snapshot_store.py`、`offline_snapshot_diff.py`
- 导出与导入：`inferbench/adapters/export/fleet_snapshot_exporter.py`、`fleet_snapshot_importer.py`
- 应用编排：`inferbench/application/fleet_snapshot_uc.py`（支持 `embed_linked_experiments_bundle` 单文件组合包导出与 `import_auto` 统一智能识别双向导入）
- HTTP / CLI / UI：`routes_fleet_exports.py`、`routes_offline_snapshots.py`（含 `POST /v1/offline/import`）、`cmd_api_offline.py`、`offline_http_client.py`、`app-fleet-export.js`、`app-offline-{snapshots,nodes,services,topology}.js`（与 PR #156 实验详情 `environment_snapshot.json` 双向联动）
