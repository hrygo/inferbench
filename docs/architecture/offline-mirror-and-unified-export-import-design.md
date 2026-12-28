# InferBench 离线镜像统一导出/导入与只读分析设计（`inferbench.mirror.v2`）

本文描述 InferBench 离线镜像的当前实现：单一 `inferbench.mirror.v2` 归档、Upload-Once 暂存提交、物理隔离只读 `mirror.db`、统一 `/v1/mirrors/*` HTTP 命名空间与集中式 `#offline` Web 工作台。旧 `inferbench.export.v1`、`fleet_snapshot.v1`、`mirror_batches` 与生产表恢复路径均已移除。

> 安全口径：纯 UTF-8 LF；示例与测试夹具仅使用占位符或 RFC 5737 地址；凭据不进入归档、日志或响应。

## 1. 目标与不变量

- **单一产品面**：导出、暂存、提交导入、批次切换/删除、只读分析与双批次对比全部位于 `/v1/mirrors/*` 与 Web UI 唯一一级工作台 `#offline`。
- **单一规范格式**：`inferbench.mirror.v2`，共四个内容域：`cluster_state/`、`metrics/`、`experiments/` + `studies/`、`preflight/`。
- **零生产写入**：导入不会修改或清空生产 `nodes`、`inference_services`、拓扑表或 `telemetry.db`。集群态势、遥测、事件、拓扑与分实例指标只写入每批次独立的 `mirror.db` 及批次目录。
- **只读台账**：导入的 Experiment 强制 `origin='imported'` 并在 `import_meta_json` 记录 `mirror_batch_id`；导入的 Study 记录 `origin='imported'` 与 `mirror_batch_id`。确认/中止实验与修改 Study 等写操作均被拒绝。删除批次时在同一控制面流程中清理该批次的只读台账副本与批次目录。
- **HTTP-first**：所有控制面能力通过 Control Plane HTTP/SSE API 与 `tool_contract.json` 暴露；已移除 `inferbench api` 包装层。本机 `inferbench mirror` 仅面向本地状态目录的运维/离线工具。
- **集中式 UI**：`runs`、`studies` 等页面只保留预填参数并跳转 `#offline?tab=export` 的入口，不再维护独立导出弹窗、离线只读视图或旧端点。

## 2. 归档规范与导出

### 2.1 归档布局（Header-First + Trailing Manifest）

```text
inferbench_mirror_<YYYYMMDD_HHMMSS>_<id8>.tar.gz
├── header.json                         # 首条目：schema_version、bundle_label、profile、domains、counts、scope、generated_at
├── cluster_state/                      # nodes.json、node_runtime_snapshots.json、services.json、node_topologies.json、global_topology.json、topology_changes.json
├── metrics/                            # schema.json、instance_metrics_wide.jsonl.gz、instance_metrics_summary.csv、
│                                       # node_telemetry_raw.jsonl.gz、node_telemetry_rollup.jsonl.gz、run_progress_samples.jsonl.gz、observability_events.jsonl.gz
├── experiments/<exp_id>/               # experiment.json + runs/<run_id>/(run.json、environment_snapshot.json、artifacts…)
├── studies/<study_id>/                 # study_bundle.json（study、tracks、waves、arms、arm_runs、waivers）
├── preflight/                          # 原始预检归档；lightweight 档省略
└── manifest.json                       # 尾条目：全部文件 path/size/sha256、header_sha256、total_uncompressed_bytes
```

### 2.2 导出范围、过滤与脱敏

- `mode`：`recent_or_all`（默认）、`studies`、`experiments`、`cluster_metrics_only`。
- `profile`：`standard` 或 `lightweight`；后者省略 `preflight/`、事件与宽表等重内容。
- 可选过滤：`experiment_ids`、`exclude_experiment_ids`、`study_ids`、`node_ids`、`since`/`until`、`recent_days`、`origin`（`local`/`imported`/`all`）、`statuses`、指标时间窗与粒度（`auto`/`raw`/`rollup`）、`include_cluster_state`、`include_metrics`、`include_experiments`、`include_preflight`、`include_instance_wide_table`。
- 默认不导出离线节点与 `stale`/`archived` 服务；可用 `include_offline_nodes`、`include_stale_services` 显式开启。
- `auto_redact=true` 对文本/JSON 执行凭据与敏感信息清洗；`auto_redact=false` 命中密钥时返回 `422`（`SECRET_LEAK_BLOCKED`）并阻止导出。
- `sensitivity_mode`：`internal_raw` 保留节点 IP 等内部标识但始终剥离凭据；`redacted` 对节点 ID/IP/主机名、实验/计划/运行载荷、环境快照及文本制品做确定性匿名化，跳过二进制与原始预检归档。历史运行缺少环境快照时导出侧回退合成后再匿名化。
- `dry_run=true` 同步返回四域计数、匹配实验/Study 与体积预估，不读取大批遥测或制品内容。
- 流式写出采用分块哈希与 `tar.addfile`，避免大文件整块读入内存；`server` 支持 `?async=true` 异步任务与进度轮询。

### 2.3 安全验证

- 拒绝路径穿越（绝对路径、`..`、NUL）、重复条目、符号/硬链接、设备/FIFO；强制校验 `header_sha256`、`manifest.json` 中全部条目 SHA-256，拒绝未登记文件。
- 四重解压限制：压缩体积 `1 GiB`、条目数 `10_000`、解压总字节 `2 GiB`、压缩比 `100`（实际字节流式计数）。
- 格式/校验失败返回 `422`，超限返回 `413`，并立即清理临时文件。

## 3. 存储隔离与 Upload-Once 导入

### 3.1 控制面数据库（迁移 `008_mirror_batches_and_instance_metrics.sql`）

- `offline_snapshots`：批次目录表，记录 `snapshot_id`（API 中为 `batch_id`）、`display_name`、来源/时间窗、`sensitivity_mode`、`archive_sha256`、`source_filename`、`db_relpath`、`size_bytes`、`imported_by`/`imported_at`、`profile`、`domains_json`、`warnings_json`、`is_active`、`role_owner` 等；部分唯一索引保证至多一个激活批次。
- `mirror_import_stages`：Upload-Once 暂存状态表，记录 `staged_token`、`archive_sha256`、`filename`、`file_path`、`size_bytes`、`status`（`staged`/`committing`/`committed`/`expired`）、`expires_at`、`result_json`。
- 导入的 Experiment 进入 `experiments`（`origin='imported'`，`import_meta_json.mirror_batch_id`）；Study 进入 `studies`（`origin='imported'`，`mirror_batch_id`）。生产节点、服务、拓扑、遥测表不会被写入。
- 兼容旧库：启动时通过 `_ensure_column` 为 `studies` 补齐 `origin`/`mirror_batch_id`；不修改历史迁移内容。

### 3.2 每批次独立只读 `mirror.db`

导入提交在 `<state_dir>/offline_snapshots/<batch_id>/` 下生成批次目录，包含解包后的归档制品与只读镜像库 `mirror.db`。镜像库表包括：

- 集群态势与拓扑：`mirror_nodes`、`mirror_node_runtime_snapshot`、`mirror_services`、`mirror_service_members`、`mirror_node_topologies`、`mirror_topology_revisions`、`mirror_topology_changes`、`mirror_global_topology`；
- 遥测与事件：`mirror_telemetry_rollup`、`mirror_telemetry_raw`、`mirror_service_telemetry_rollup`、`mirror_service_telemetry_snapshot`、`mirror_highlight_windows`、`mirror_observability_events`；
- 分实例汇总与关联：`mirror_instance_metrics_summary`（按 `service_id/instance_id/node_id/role` 主键）、`mirror_linked_experiments`、`mirror_meta`。

读取连接统一使用 SQLite URI `mode=ro`，服务层只在创建阶段写库。分实例指标列表来自 `mirror_instance_metrics_summary`；单实例时序按需流式读取批次目录中的 `metrics/instance_metrics_wide.jsonl.gz` 并降采样。双批次对比直接读取两个只读镜像库的摘要与拓扑数据。

### 3.3 Upload-Once 状态机与崩溃安全

1. **暂存**（`POST /v1/mirrors/import/stage`）：HTTP 流直接写入同盘 `.staging/<token>.tar.gz` 并同步计算 SHA-256；先按 `offline_snapshots.archive_sha256` 短路重复包（返回 `status=duplicate`，立即删档），否则单遍流式扫描校验 `header.json`/`manifest.json`，写入 `mirror_import_stages` 并返回 `staged_token`、TTL（30 分钟）与四域预检摘要。
2. **提交**（`POST /v1/mirrors/import/commit`）：持共享写锁将状态置为 `committing` → 解压制品到临时目录 → 创建批次目录与只读 `mirror.db` → 将实验/Study 以只读记录写入主库台账（`conflict_policy`：`skip`/`overwrite`/`error`）→ 同事务更新暂存为 `committed`、写入 `result_json` 并将幂等期延长 24 小时。任一步失败回滚台账事务、清理临时/批次目录，并把暂存恢复为 `staged`；成功提交后尽力删除暂存归档。
3. **幂等**：同一 `staged_token` 在 24 小时幂等期内重复提交直接返回原结果；并发提交返回 `409`；过期/不存在返回 `410`。
4. **配额与启动恢复**：暂存区上限 3 份 / 4 GiB，按 LRU 回收且不驱逐 `committing`；启动时把僵尸 `committing` 回退为 `staged`（或过期回收），并清理未完成导出任务（`SERVER_RESTARTED`）。
5. **删除批次**（`DELETE /v1/mirrors/batches/{batch_id}`）：校验 owner/admin 后，先删除该批次的只读导入实验与 Study 台账副本，再删除 `offline_snapshots` 记录与批次目录；不会删除任何生产节点或遥测数据。

## 4. 统一 HTTP API（`/v1/mirrors/*`）

所有路由按现有认证体系鉴权；批次 `activate`/`delete` 额外要求批次导入者本人或管理员。`GET /v1/health` 返回 `runtime_mode` 与 `active_mirror_batch`。

| 方法与路径 | 说明 |
|---|---|
| `GET /v1/mirrors` | 查询导出任务与已导入批次（统一列表） |
| `POST /v1/mirrors/export` | 创建导出或 `dry_run=true` 预览；`?async=true` 创建异步任务 |
| `GET /v1/mirrors/exports/{export_id}`（单数 `export` 别名） | 查询导出进度/结果 |
| `GET /v1/mirrors/exports/{export_id}/download`（单数别名） | 下载已完成归档，附 `X-Mirror-SHA256` |
| `POST /v1/mirrors/import/stage` | Upload-Once 流式上传校验，返回 `staged_token` 或重复短路 |
| `POST /v1/mirrors/import/commit` | 凭 `staged_token` 幂等提交；`conflict_policy=skip|overwrite|error` |
| `DELETE /v1/mirrors/import/stage/{staged_token}` | 取消暂存并回收文件（`committed` 态幂等 `204`，`committing` 返回 `409`） |
| `GET /v1/mirrors/batches` | 批次列表与当前激活批次 |
| `GET /v1/mirrors/batches/{batch_id}` | 批次元数据 |
| `POST /v1/mirrors/batches/{batch_id}/activate` | 切换当前激活批次（owner/admin） |
| `DELETE /v1/mirrors/batches/{batch_id}` | 删除批次及只读台账副本（owner/admin） |
| `GET /v1/mirrors/batches/{batch_id}/metrics/instances` | 分实例指标分页/排序/筛选/CSV；`page_size<=200`，排序列白名单 |
| `GET /v1/mirrors/batches/{batch_id}/metrics/instances/series?instance_id=` | 单实例时序曲线（支持含 `/` 的 K8s 实例 ID，兼容 `/{instance_id:path}/series`），`max_points<=1000` |
| `GET /v1/mirrors/compare?left=&right=` | 双批次只读差异对比 |
| `GET /v1/mirrors/batches/{batch_id}/overview` | 批次只读总览与摘要 |
| `GET /v1/mirrors/batches/{batch_id}/nodes` | 只读节点列表 |
| `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/observability` | 只读节点态势/摘要 |
| `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/telemetry` | 只读节点遥测时间范围查询 |
| `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/topology` | 只读节点拓扑 |
| `GET /v1/mirrors/batches/{batch_id}/services` | 只读服务列表 |
| `GET /v1/mirrors/batches/{batch_id}/services/{service_id}` | 只读服务详情 |
| `GET /v1/mirrors/batches/{batch_id}/services/{service_id}/telemetry` | 只读服务遥测 |
| `GET /v1/mirrors/batches/{batch_id}/topology/global` | 只读全局拓扑 |
| `GET /v1/mirrors/batches/{batch_id}/topology/changes` | 只读拓扑变更 |
| `GET /v1/mirrors/batches/{batch_id}/events` | 只读可观测事件 |
| `GET /v1/mirrors/batches/{batch_id}/linked-experiments` | 批次关联实验/运行清单 |

旧 `/v1/exports`、`/v1/fleet-exports/*`、`/v1/offline-snapshots/*`、`/v1/offline/import` 路由已退役。

## 5. 集中式 Web UI 与 CLI / Skills

### 5.1 `#offline` 唯一工作台

- 左侧导航仅保留一个「离线分析」入口（`#offline`）；旧 `offline-snapshots`/`offline-nodes`/`offline-services`/`offline-topology` 视图与独立导出弹窗已删除。
- 三个子 Tab：**镜像导出**（4 张范围卡、默认约定胶囊、可跳过的高级选项透明显隐）、**镜像导入**（Upload-Once 暂存卡与冲突策略）、**历史与只读分析**（批次时间切片切换）。
- 历史详情内嵌 5 个只读 Tab：分实例指标（分页/排序/筛选/展开曲线）、只读节点、只读服务、集群拓扑、快照对比。
- `runs` 批量/详情与 `studies` 的导出动作只做 `navigateToOffline({tab:"export", ...})` 预填跳转，不再直接执行独立导出弹窗。
- 激活批次存在时显示 Sticky Banner 标识当前离线时间切片，避免误认为实时在线集群。

### 5.2 CLI 与 Agent Skills

- 本地 CLI 保留 `inferbench mirror export|inspect|import|list` 用于直接操作本地状态目录；`inferbench doctor` 仅使用最小健康检查客户端。
- 远程控制面操作不提供 `inferbench api` 包装，改由 Control Plane HTTP/SSE API、`tool_contract.json`（101 个 `tools` + 10 个 `node_deploy_tools` = 111 个工具）与 11 个 Agent Skills 驱动。
- `tool_contract.json` 覆盖全部 `/v1/mirrors/*` 只读与写工具；`inferbench-observability` 承载统一离线参考文档，`inferbench-analysis`/`topology`/`operator` 等技能分别覆盖证据导入、只读拓扑和总控路由。

## 6. 代码落点与测试

| 层 | 关键模块 |
|---|---|
| 领域/端口 | `domain/fleet_snapshot.py`、`domain/topology.py`、`domain/study.py`、`ports/export.py`、`ports/fleet_snapshot.py` |
| 应用 | `application/export_uc.py`、`application/import_uc.py`、`application/study_service.py` |
| 适配器 | `adapters/export/mirror_exporter.py`、`mirror_importer.py`、`mirror_import_db.py`、`cluster_metrics_io.py`、`adapters/storage/offline_snapshot_store.py`、`offline_snapshot_diff.py`、`mirror_stage_repo.py` |
| 接口 | `interfaces/control_api/routes_mirrors.py`、`schemas.py`、`service.py`、`interfaces/web_ui/index.html`、`app-offline*.js`、`interfaces/cli/cmd_mirror.py` |

验收覆盖：

- `tests/inferbench/test_offline_mirror_unified.py`：导入隔离（生产表不变、`mirror.db` 可只读查询、实验/Study 只读与批次关联、批次删除清理）、redacted 匿名化与环境快照回退、UI 集中化静态门禁。
- `tests/test_mirror_pr1_collection_and_storage.py`、`test_mirror_pr2_export_import_security_perf.py`、`test_mirror_pr3_api_and_cli.py`、`test_mirror_pr4_web_ui_e2e.py`：采集口径、安全/性能、统一 API 与 Web UI 交互。
- `tests/inferbench/test_agent_skills_sync.py`、`test_cli_and_skills.py`、`test_clean_architecture_boundaries.py`：工具契约 111 项同步、HTTP-first CLI 收敛与架构边界。
