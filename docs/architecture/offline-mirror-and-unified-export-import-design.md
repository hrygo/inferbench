# InferBench 离线分析统一镜像导出与导入详细设计方案（`inferbench.mirror.v2`）

> **版本**：`v2.5（五轮审查定稿 · 零兼容洁净重构）` ｜ **日期**：2026-12-27 ｜ **适用仓库**：`InferBench`
> **前置参考**：[系统总架构](./architecture.md) ｜ [拓扑发现与逻辑服务设计](./topology-discovery-and-logical-service-design.md) ｜ [多臂（A/B/N）对照实验平台设计](./multi-arm-ab-study-platform-design.md)
> **架构前提**：当前导入导出功能尚未投入线上生产服务，**无需考虑对旧版 `inferbench.export.v1` / `handback_compat/` 的向后兼容**，采用单一规范格式一次性洁净重构。
> **安全与合规口径**：纯 UTF-8 LF，严禁写入真实主机名、内网 IP 或凭据。

---

## 一、背景、代码库深度调研与业界最佳实践对标

### 1.1 双机跨网业务模型
InferBench 的离线分析闭环天然运行在物理隔离的两台机器上：
- **A 机（内网集群控制面 / `runtime_mode="online"`）**：接入算力节点与推理服务，负责拓扑发现、高频遥测采集、单次压测与 A/B/N 对照实验，并将**实时集群态势 + 高维分实例指标（含 Token 产出）+ 实验与对照记录**打包为单一镜像归档（`.tar.gz`）。
- **B 机（离线分析机 / 个人工作站 / `runtime_mode="offline"`）**：通过显式启动参数 `--offline` 运行，无在线算力节点，通过**唯一导入入口**一次性上传暂存并原子提交镜像包，在离线 Web UI 中完整还原 A 机导出时刻的节点/服务/拓扑时间切片、分实例高维指标与实验/对照全貌，并一步完成离线分析与证据仓入库。

### 1.2 项目现状深度调研结论
对现有实现（`handback_v2_exporter.py`、`handback_v2_importer.py`、`engine_prom.py`、`warehouse_bundle.py`、`app.py`、`routes_exports.py`、`app-workspace.js`、`app-export.js`、`app-studies.js`、`001..007*.sql`）逐行核验后，识别出 6 项结构性缺陷：

| 调研发现 | 现有代码位置与现状 | `v2.5` 洁净重构决策 |
| :--- | :--- | :--- |
| **1. `handback_compat/` 冗余双写** | `handback_v2_exporter.py` 在同一归档内把 `_raw.tar.gz` 和 `perf_*.json` 同时写进 `experiments/` 与 `handback_compat/`，且 `fpath.read_bytes()` 整文件入内存 | **彻底废除 `inferbench.export.v1` 与 `handback_compat/`**，改为单一规范格式 `inferbench.mirror.v2` 并全链路流式写出 |
| **2. 预检慢且存在二次上传风险** | `manifest.json` 置尾导致预检慢；传统 `dry_run` + `import` 导致大包上传两次 | 采用 **Header-First + Trailing Manifest** 与 **Upload-Once 两步暂存提交**（`stage` 单次流式上传暂存并单遍扫包验签 + `commit` 秒级提交） |
| **3. 导入缺少数据库事务原子性** | `handback_v2_importer.py` 循环逐条写 SQLite，中途异常仅删文件、数据库留半成品 | 采用 **Stage-Then-Commit 四步崩溃安全原子导入**，同盘暂存 + 单一 SQLite 事务提交 + 失败零残留 |
| **4. 缺失实时集群态势、Study 元数据与 B 机首屏引导** | 仅导实验/运行，未导节点/服务/拓扑与 `studies`；`app-workspace.js` 在无在线节点时强制将管理员跳到 `nodes` 部署页 | 升级为全维镜像；`runtime_mode="offline"` 接管首屏与总览 Hero 引导 |
| **5. 引擎采集缺少生成 Token、窗口延迟与分实例保留** | `engine_prom.py` 未采 `generation_tokens_total`，累计直方图直接相除并非瞬时延迟，且多实例折叠为节点均值 | 补采生成 Token 与原始延迟累计对并保留 `per_endpoint` 明细，宽表严格做相邻采样点窗口差分 |
| **6. 证据仓扫描耦合与前端入口分散** | `warehouse_bundle.py` 递归扫全部 `.json` 会误扫新目录；前端导出散落 4 处、导入藏在 `runs` 顶栏 | `warehouse_bundle.py` 升级为三类目录白名单；Web UI 新增一级模块 `#offline` 统一收口 |

### 1.3 业界最佳实践对标与落地转化

| 实践领域 | 业界标杆与规范 | 核心工程原则 | 在 InferBench `mirror.v2` 中的落地 |
| :--- | :--- | :--- | :--- |
| **归档安全校验** | OpenSSF `pyscg-0012`、Microsoft TAR/ZIP 安全指南 | 防路径穿越、拒绝符号/硬链接、四重解压限制（压缩体积 + 条目数 + 解压总字节 + 压缩比）、流式真实字节计数 | 强校验链：`MAX_ARCHIVE_COMPRESSED_BYTES = 1 GiB`、`MAX_ARCHIVE_ENTRIES = 10_000`、`MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 GiB`、`MAX_DECOMPRESSION_RATIO = 100`、全载荷受 `manifest.json` SHA-256 覆盖 |
| **流式打包与 Upload-Once** | OCI Image Layout / WAL Snapshot | 单遍流式写盘不撑爆内存；大文件仅上传一次 | `header.json` 置首 + 流式分块写盘（`compresslevel=3`）+ `manifest.json` 置尾；导入端 `stage` 单次流式上传暂存验签 + `commit` 凭 `staged_token` 幂等提交 |
| **可观测性指标建模** | OpenTelemetry / Prometheus Counter & Histogram 规范 | 累计计数器与直方图必须按相邻采样点差分；Counter 重置、首点与长断采严禁伪造速率或填 `0` | 统一延迟与 Token 差分保护（首点/断采/重置一律 `null`）；区分 `exclusive`/`shared`/`node_fallback` 卡归属并按最保守降级聚合，防显存重复加总 |
| **离线分析数仓友好** | DuckDB / Pandas / Polars 生态 | 零依赖流式行存（JSONL.GZ）+ BI 即开汇总（CSV）+ 显式 Schema | 镜像内置 `instance_metrics_wide.jsonl.gz` + `instance_metrics_summary.csv` + `metrics/schema.json` |
| **多批次幂等与时间切片** | MLOps 离线同步（MLflow / W&B Offline Sync） | 相同归档哈希幂等去重；不同批次隔离可切换对比 | `mirror_batches` 按 `archive_sha256` 去重并用 DB 部分唯一索引保障单激活态，B 机顶部 Sticky Banner 支持多批次切换 |

---

## 二、全维镜像内容域与高维分实例指标模型

### 2.1 四大内容域全景（`inferbench.mirror.v2`）

| 内容域 | 默认状态 | 数据来源（仓库真实表/接口） | B 机离线价值 |
| :--- | :---: | :--- | :--- |
| **域 1：实时集群态势**（`cluster_state/`） | **默认开启** | `nodes`、`node_runtime_snapshot`、`inference_services`、`inference_service_members`、`node_topology_snapshots`、`topology_change_events`、`get_global_topology()` | 在 B 机以**“镜像时间切片只读态”** 1:1 还原 `算力节点`、`推理服务`、`集群拓扑` 3 个视图，支持多批次切换 |
| **域 2：高维分实例指标**（`metrics/`） | **默认开启** | `node_telemetry_raw`（含 `cards_json` + `per_instance_json`）、`node_telemetry_rollup`、`run_progress_samples`、`observability_events` + `inference_service_members` | 还原节点与每卡历史曲线，并流式物化**分实例高维宽表与汇总 CSV**（TTFT / TPOT / HBM 水位 / KV 水位 / **Token 产出与单卡吞吐**） |
| **域 3：实验与 A/B/N 对照**（`experiments/` + `studies/`） | **默认开启**（支持“仅态势与指标”模式跳过） | `experiments`、`experiment_plans`、`runs`、`run_stages`、实验制品 + `studies` / `study_tracks` / `study_waves` / `study_arms` / `study_arm_runs` / `study_waivers` | 完整还原单次压测详情与多臂 A/B/N 对照记分卡、门禁与豁免审计 |
| **域 4：原始环境采集证据**（`preflight/`） | **标准规格开启 / 轻量规格省略** | `artifacts/_preflight/*_raw.tar.gz` | 供深度离线排障与硬件/驱动原始日志溯源 |

### 2.2 采集层补齐与存储增量（线上常驻态也能产出分实例延迟与 Token 数据）
1. **`engine_prom.py` 补采指标**：
   - **生成 Token 产出计数（`generation_tokens_total`）**：解析 `sglang:generation_tokens_total`、`vllm:generation_tokens_total`、`mindie_generation_tokens_total`、`trtllm_generation_tokens_total`。
   - **引擎原生延迟累计对（用于窗口差分，严禁直接相除当作瞬时延迟）**：采集并保留原始累计对 `ttft_sum_s` / `ttft_count`（`sglang:time_to_first_token_seconds_{sum,count}`、`vllm:time_to_first_token_seconds_{sum,count}`）与 `tpot_sum_s` / `tpot_count`（`sglang:inter_token_latency_seconds_{sum,count}`、`vllm:time_per_output_token_seconds_{sum,count}`）。
   - **投机解码计数**：解析 `draft_tokens_total` / `accepted_tokens_total`。
   - **保留分实例明细**：`aggregate_engine_metrics()` 返回值增补 `per_endpoint: dict[str, EngineMetricsSnapshot]`，按 `metrics_url` 保留单实例快照。
2. **存储增量字段（统一随 `008_mirror_batches_and_instance_metrics.sql` 幂等迁移，不修改 `003` 历史迁移）**：
   - `node_telemetry_raw` 增补：`engine_generation_tokens_total INTEGER`、`per_instance_json TEXT NOT NULL DEFAULT '[]'`（内含每个端点的 `metrics_url`、Token 计数、`spec_draft_tokens_total`、`spec_accepted_tokens_total`、`ttft_sum_s`/`ttft_count`、`tpot_sum_s`/`tpot_count` 及 KV/队列指标）。
   - `node_telemetry_rollup` 增补：`engine_prompt_tokens_delta INTEGER`、`engine_generation_tokens_delta INTEGER`、`engine_output_tok_s_avg REAL`、`engine_output_tok_s_max REAL`。

### 2.3 高维分实例宽表 Schema 与数据口径硬规则
通过 `inference_service_members`（`service_id` × `instance_id` × `node_id` × `role` × `physical_device_indices_json` × `metrics_urls_json`）联表物化 `metrics/instance_metrics_wide.jsonl.gz` 与 `metrics/instance_metrics_summary.csv`：

| 维度组 | 字段清单 | 精准口径与硬防护规则 |
| :--- | :--- | :--- |
| **1. 高维定位与归属键** | `ts_ns`、`ts_iso`、`service_id`、`service_name`、`instance_id`、`role`（`prefill`/`decode`/`unified`）、`node_id`、`physical_device_indices`、`card_count`、`card_ownership`（`exclusive`/`shared`/`node_fallback`）、`model`、`engine`、`experiment_id`、`run_id`、`stage_name` | **角色缺省**：非 PD 分离服务缺失 `role` 默认归入 `unified`。<br>**单点卡归属优先级**：① `physical_device_indices` 非空且无同节点其他活跃实例重叠 → `exclusive`；② 非空但与其他实例存在卡号交集 → `shared`；③ 为空或未知 → `node_fallback`。<br>**窗口汇总降级**：若同一实例在导出时间窗内发生过卡归属动态切换，汇总行 `card_ownership` 取**最保守降级值**（`node_fallback > shared > exclusive`）；**仅全窗保持 `exclusive` 允许跨实例加总显存**，`shared` 与 `node_fallback` 严禁跨实例累加 HBM。 |
| **2. 分实例 Token 产出与吞吐（核心）** | **累计与增量**：`prompt_tokens_total`、`generation_tokens_total`、`cached_tokens_total`、`total_tokens_total`、`prompt_tokens_delta`、`generation_tokens_delta`、`cached_tokens_delta`<br>**速率与单卡效率**：`input_tok_s`、`output_tok_s`、`total_tok_s`、`output_tok_s_per_gpu`、`goodput_tok_s`、`goodput_tok_s_per_gpu`、`cum_rps`、`win_rps`、`cum_tps`、`win_tps`<br>**投机效率**：`spec_draft_tokens_total`、`spec_accepted_tokens_total`、`spec_accept_rate` | **统一差分硬规则**：① 窗口内**第 1 个采样点**无 `prev`，`*_delta` 与 `*_tok_s` 严格置 `null`；② **Counter 重置**（`curr < prev`）时，`*_delta` 与 `*_tok_s` 均置 `null`；③ **长断采保护**：当 `dt_sec <= 0` 或 `dt_sec > max_rate_gap_sec`（默认 `max(120s, 3 * sampler_interval_sec)`，可配置）时，`*_tok_s` 置 `null`；④ **单卡与 Goodput 防放大规则**：`goodput_tok_s` 源自压测 `run_progress_samples`（窗口满足实验计划 TTFT/TPOT SLO 门限时取 `win_tps`，未达标取 `0`，非压测或未设门限时置 `null`）；**仅当该压测 Run 关联唯一目标服务实例（`len(target_instances) == 1`）且 `card_ownership == "exclusive"` 时**，才向分实例行写入 `goodput_tok_s` 与 `goodput_tok_s_per_gpu = goodput_tok_s / max(1, card_count)`；多实例聚合压测场景下分实例行统一置 `null`（仅在 Run/Service 级按总 `card_count` 计算），防止单卡 Goodput 被放大 $N$ 倍；`output_tok_s_per_gpu = output_tok_s / max(1, card_count)`（仅 `exclusive` 时计算，否则 `null`）；⑤ **投机接受率**：`spec_accept_rate = spec_accepted_tokens_delta / spec_draft_tokens_delta`（相邻点窗口差分，首点、断采超窗、Counter 重置或 `spec_draft_tokens_delta <= 0` 一律置 `null`）。 |
| **3. 延迟维度** | **压测分位**：`ttft_p50_ms`、`ttft_p95_ms`、`tpot_p95_ms`、`itl_p95_ms`、`win_ttft_p95_ms`、`win_tpot_p95_ms`、`in_flight`、`win_error_rate`<br>**线上窗口实时均值**：`engine_ttft_win_avg_ms`、`engine_tpot_win_avg_ms` | 压测分位来自 `run_progress_samples`（非压测窗口置 `null`）；线上窗口均值按相邻点差分计算：`(sum_curr - sum_prev) / (count_curr - count_prev) * 1000`，遇到首点、`dt_sec <= 0`、`dt_sec > max_rate_gap_sec`、`sum_delta < 0` 或 `count_delta <= 0` 时一律严格置 `null`。 |
| **4. HBM 与硬件水位** | `inst_hbm_used_gib`、`inst_hbm_total_gib`、`inst_hbm_peak_pct`、`inst_hbm_avg_pct`、`inst_card_util_avg_pct`、`inst_card_util_imbalance_pct`、`inst_card_temp_max_c`、`inst_card_power_total_w`、`host_ram_pct`、`cpu_util_pct` | 从 `node_telemetry_raw.cards_json` 按 `physical_device_indices` 精准切片；`node_fallback` 时回退节点聚合值并标明 `card_ownership="node_fallback"`。 |
| **5. 引擎内部水位** | `engine_kv_cache_usage_pct`、`engine_cache_hit_rate`、`engine_queue_depth`、`engine_running_requests`、`engine_retracted_total`、`engine_queue_time_avg_ms`、`engine_prefill_time_avg_ms`、`engine_decode_time_avg_ms` | 优先取 `per_instance_json` 中匹配 `metrics_urls` 的单实例数据，缺失时回退节点级。 |

配套生成的 **`metrics/instance_metrics_summary.csv`**（与 SQLite `mirror_instance_metrics_summary` 列口径严格对齐）默认按 **`(service_id, role, instance_id, node_id)`** 分组聚合，严格隔离 PD 分离架构下的 `prefill` 实例（主看 `input_tok_s_avg`/`input_tok_s_peak`、`ttft`、`engine_prefill_time_avg_ms`）与 `decode` 实例（主看 `output_tok_s_avg`/`output_tok_s_peak`、`tpot`、`engine_decode_time_avg_ms`、`spec_accept_rate`），防止 `prefill` 实例极低的 `output_tok_s` 拉低整体均值。

---

## 三、统一信息架构与交互/UI 详细设计

### 3.1 一级模块：`离线分析`（`#offline`）、双机首屏路由与僵尸任务收口
1. **权威模式判定（`runtime_mode`）**：由控制面显式启动参数 `--offline` 决定（默认 `"online"`），通过 `GET /v1/health`（位于 `inferbench/interfaces/control_api/app.py`）返回 `runtime_mode` 与 `active_mirror_batch`。
2. **B 机离线态首屏路由与 Hero 引导**（修复 `app-workspace.js:343-347` 误跳 `nodes` 问题）：
   - 当 `runtime_mode === "offline"` 且用户未指定 URL hash 时：
     - **无已导入批次** → 默认直达 `#offline?tab=import`；
     - **已有已导入批次** → 默认落 `#offline?tab=history`（同时总览页 `overview` Hero 切换为当前激活镜像批次的态势摘要与“导入新镜像 / 切换批次”入口，隐藏“SSH 一键部署节点”）。
3. **全局上下文提示（Sticky Mirror Banner）**：B 机存在激活镜像批次时，在主内容区顶部常驻轻量条，显示 `当前镜像批次：<bundle_label> · 采集于 <source_generated_at>` 并内置一键切换下拉框，防止切到 `算力节点`/`集群拓扑` 时误以为是实时在线状态。
4. **子工作台 Tab 与分散入口清理**：
   - `#offline` 内设 3 个子 Tab：**`镜像导出`**（A 机默认首屏）、**`镜像导入`**（B 机默认首屏，全站唯一入口）、**`历史与报告`**（通过 `GET /v1/mirrors` 内联进度字段直接支撑 `running` 态断线续轮询，无需 N+1 查详情）。
   - **启动僵尸任务收口（导出 + 导入双表）**：控制面启动初始化时同步清理两类遗留中间态：① 复用 `001_init.sql` 既有的 `control_exports` 表，将残留 `status = 'running'` 导出任务收口为 `status = 'failed'` 且写入 `error_code = "SERVER_RESTARTED"`；② 扫描 `mirror_import_stages` 表中残留 `status = 'committing'` 的导入暂存记录，未过 30min TTL 回退为 `status = 'staged'`（允许重试提交或取消），已过 TTL 置 `status = 'expired'` 并立即删除暂存文件，防止崩溃重启后永久占用配额。
   - **清理旧分散入口**：彻底删除 `runs` 顶栏 `btn-import-snapshot`、`btn-export-all` 及原 `app-export.js` 独立弹窗；仅在 `runs` 批量条（单按钮）、`runs` 详情抽屉与 `studies` 操作栏保留轻量「导出此项镜像」预填跳转（`#offline?tab=export&preset=...`）。

### 3.2 镜像导出：约定大于配置 + 4 张正交卡 + Step 1/2/3 可跳过流程

```mermaid
flowchart LR
  S1["Step 1：选择范围（必选·默认已就绪）<br/>4 张正交卡片：近期/全量产出(默认近7天) · A/B/N对照 · 精准挑选 · 仅实时态势与指标<br/>可点击「当前约定摘要胶囊」直达 Step 2/3"]
  S2["Step 2：内容域与精细过滤（可选·可跳过）<br/>态势开关 · 指标时间窗与粒度(auto/raw/rollup) · 实验来源/状态/节点/单条排除"]
  S3["Step 3：打包与交付选项（可选·可跳过）<br/>规格(标准全维 vs 轻量复盘) · 脱敏开关 · 批次备注"]
  EX["异步流式生成（POST /v1/mirrors/export?async=true）<br/>进度条（刷新可续）→ 下载 .tar.gz + SHA-256"]

  S1 -->|"主按钮：按默认约定立即导出（跳过 2、3）"| EX
  S1 -->|"可选：下一步精细调节"| S2
  S2 -->|"跳过打包配置，直接导出"| EX
  S2 -->|"可选：下一步打包选项"| S3
  S3 -->|"确认并生成镜像"| EX
```

- **Step 1：4 张正交场景卡片（互斥边界清晰）**：
  1. **近期 / 全量产出（默认）**：按时间窗导出实验 + 实时态势 + 高维指标，内置快捷芯片 `24 小时` / `7 天（默认）` / `30 天` / `全部` / `自定义区间`。
  2. **A/B/N 对照实验**：按 `study_ids` 勾选 1 个或多个 Study，打包其全部对照臂、Study 元数据、实时态势与该对照周期内的分实例高维指标。
  3. **精准挑选实验**：按 `experiment_ids` 搜索并勾选指定实验（详情抽屉快捷跳转自动定位此处）。
  4. **仅实时态势与高维指标（不含实验）**：零实验巡检与 Token 产出核算专用（默认最近 `24h`，可切 `1h / 6h / 24h / 7d`），只导出算力节点、服务/集群拓扑与分实例高维指标。
- **可点击「当前约定摘要胶囊」**：在主按钮「按默认约定立即导出」上方一行展示 `实时态势: 开` · `指标: auto` · `脱敏: 开` · `规格: 标准`。不改可直接点主按钮**跳过 Step 2/3 一键导出**；点击任意胶囊则直达 Step 2 或 Step 3 对应控件，做到零配置下的完全透明。
- **Step 2（内容域与精细过滤 · 可跳过）**：调节态势子域开关、指标时间窗与粒度（`auto` / `raw` / `rollup`）、分实例宽表开关，以及实验来源（默认 `local`）、状态（默认 `COMPLETED`）、节点与单条排除（`exclude_experiment_ids`）。
- **Step 3（打包与交付选项 · 可跳过）**：切换规格（`standard` 默认 vs `lightweight` 剔除 `_preflight` 仅留 `rollup` + 分实例 CSV）、脱敏开关（默认开）、批次备注（`bundle_label`）。

### 3.3 镜像导入：Upload-Once 两步暂存提交（消除大包二次上传）
1. **Step A（单次流式上传与预检 — `POST /v1/mirrors/import/stage`）**：
   - 用户拖入 `.tar.gz` 后仅上传一次。服务端先将 HTTP 流直接写入同盘暂存文件 `artifacts/.staging/<staged_token>.tar.gz` 并同步计算 `archive_sha256`（受单包压缩字节硬上限 `1 GiB` 实时截断）；流接收完毕后先比对 `mirror_batches.archive_sha256`，若命中重复包则立即删档并返回 `200 OK` 短路响应 `{ "status": "duplicate", "already_imported": true, "duplicate_of_batch_id": "...", "staged_token": null }`（跳过扫包与入库）；否则对暂存归档执行单遍流式扫描，读取首条目 `header.json` 并校验 `manifest.json`，持久化 `mirror_import_stages` 记录，返回 `staged_token`、TTL 倒计时（30min）与四域预检摘要。
2. **Step B（一键提交或取消 — `POST /v1/mirrors/import/commit` / `DELETE /v1/mirrors/import/stage/{token}`）**：
   - 默认约定：`conflict_policy = "skip"`（合法枚举：`"skip" | "overwrite" | "error"`）+ `restore_cluster_state = (runtime_mode == "offline")` + `restore_metrics = true` + `auto_analyze = true`（折叠区可调）。
   - 点击「确认导入」仅发送轻量 JSON `{ "staged_token": "..." }`，后端秒级完成原子提交；点击「取消」则调用 `DELETE` 立即回收暂存文件。

### 3.4 UI 与前端性能约束（零 CDN 原生 JS）
- **导航响应式**：桌面端侧边栏归入“观测审计”组末尾（或独立“离线分析”组），遵循 `⌘B` 折叠态与既有 CSS Design Tokens；移动端底部 Tab 栏严格维持 `≤ 5` 个高频项（其余收进“更多”抽屉），防止小屏换行挤压。
- **分实例指标大表分页与按需懒加载**：`#offline` 分实例指标表由后端分页排序（`GET /v1/mirrors/batches/{batch_id}/metrics/instances?page=1&page_size=50&sort=hbm_pct_peak:desc&role=...`），严禁前端一次性拼接全量 DOM；单实例时序曲线在用户点击展开某实例行时按需调用 `GET /v1/mirrors/batches/{batch_id}/metrics/instances/{instance_id}/series` 懒加载渲染。

---

## 四、`inferbench.mirror.v2` 归档规范、安全防线、性能工程与存储设计

### 4.1 单遍流式归档结构（Header-First + Trailing Manifest）

```text
inferbench_mirror_<YYYYMMDD_HHMMSS>_<id8>.tar.gz
├── header.json                           # [第 1 个条目] 毫秒级预检头：schema_version="inferbench.mirror.v2", bundle_label, profile, domains, counts, source_meta, generated_at
├── cluster_state/                        # [域 1] nodes.json, node_runtime_snapshots.json, services.json, node_topologies.json, global_topology.json, topology_changes.json
├── metrics/                              # [域 2] schema.json, instance_metrics_wide.jsonl.gz, instance_metrics_summary.csv, node_telemetry_raw.jsonl.gz, node_telemetry_rollup.jsonl.gz, run_progress_samples.jsonl.gz, observability_events.jsonl.gz
├── experiments/<exp_id>/                 # [域 3a] experiment.json + runs/<run_id>/(run.json, environment_snapshot.json, artifacts...)
├── studies/<study_id>/                   # [域 3b] study_bundle.json (study + tracks + waves + arms + arm_runs + waivers)
├── preflight/                            # [域 4] <node>_*_raw.tar.gz（lightweight 模式省略）
└── manifest.json                         # [最后一个条目] 全量文件清单（path, size, sha256）+ header_sha256 + total_uncompressed_bytes
```

### 4.2 安全解包与暂存状态机硬护栏（对齐 OpenSSF `pyscg-0012`）
- **路径与类型拦截**：规范化 POSIX 相对路径，拒绝绝对路径、`..`、NUL 字节、重复条目、符号链接、硬链接、设备文件与 FIFO。
- **四重解压硬上限**：单包上传压缩体积上限 **`MAX_ARCHIVE_COMPRESSED_BYTES = 1 GiB`**（流式接收超限立即中止删档并返回 `413 Payload Too Large`）、`MAX_ARCHIVE_ENTRIES = 10_000`、`MAX_ARCHIVE_UNCOMPRESSED_BYTES = 2 GiB`、`MAX_DECOMPRESSION_RATIO = 100`（当解压量 > 64 MiB 且解压比 > 100 时中止），流式读取累计真实字节数。
- **全量校验与脱敏**：强制校验 `header_sha256` 及 `manifest.json` 中全部文件 SHA-256，拦截未登记文件；`auto_redact=true` 统一覆盖全部四域，关闭时命中敏感凭据仍触发 `SecretLeakBlockedError` 阻断（API 映射为 `422 Unprocessable Entity`，`error_code: "SECRET_LEAK_BLOCKED"`）。
- **Upload-Once 暂存状态机与四步崩溃安全提交协议**：
  - **状态机与并发互斥**：`mirror_import_stages.status` 遵循 `staged → committing → committed`（成功），或 `committing → staged`（可重试失败回退），或 `→ expired`（超时清理）。`commit` 获取控制面共享 `write_lock` 后先置 `committing`；并发 `commit` 串行化。
  - **四步崩溃安全提交顺序**（消除文件移动与 DB 事务之间的悬挂窗口）：
    1. 从暂存 `.tar.gz` 解压制品到同盘临时目录 `artifacts/_mirrors/.tmp-<batch_id>/` 并原子 `os.replace` 至 `artifacts/_mirrors/<batch_id>/`（**保持原暂存 `.tar.gz` 不动**）；
    2. 在单一 SQLite 事务内写入 `mirror_batches`、业务表，并同步更新 `mirror_import_stages`（`status = 'committed'`、`result_json = <MirrorImportResult>`、**`expires_at = now + 24h`**、**`file_path = ''`**）；
    3. 若任一步骤失败（含 `409 Conflict` 或 SQLite/IO 异常），回滚 DB 事务、清理 `.tmp-<batch_id>` 与 `<batch_id>` 目录，并在 `finally` 中按 TTL 回退 `mirror_import_stages.status` 为 `'staged'`（若已过 30min TTL 则置 `'expired'` 并删暂存 `.tar.gz`）——因步骤 1 未破坏暂存 `.tar.gz`，用户可改选 `skip`/`overwrite` 直接重试；
    4. SQLite 事务提交成功后，尽力删除原暂存 `.tar.gz`（删档失败仅记 warning；后台 TTL 与启动清理器**按目录扫描 `artifacts/.staging/*.tar.gz`**，以文件名 `<staged_token>` 对照 `mirror_import_stages` 表，自动回收所有 `status IN ('committed', 'expired')` 或 DB 无记录的孤儿 `.tar.gz`，杜绝 Step 2 置空 `file_path` 后崩溃导致的配额泄漏）。
  - **重启恢复与持久化幂等**：控制面启动自动收口残留的 `'committing'`（未过期回退 `'staged'`，已过期置 `'expired'` 并回收文件）；同一 `staged_token` 在 24h 幂等期内重复调用 `commit`（含重启后）均从 `result_json` 严格幂等返回原 `MirrorImportResult`。
  - **错误码与配额**：TTL（30min）过期或 token 不存在返回 **`410 Gone`**；验签失败/损坏包返回 **`422`** 并在 `finally` 即时删档；冲突策略为 `error` 命中冲突返回 **`409 Conflict`**。单机暂存区上限 **3 份 / 4 GiB**，LRU 回收持 `write_lock` 且**严禁驱逐 `committing`**；同盘 `artifacts/.staging/` 自检 `st_dev`。

### 4.3 性能工程硬规格
1. **流式写出与压缩级别优化**：打包统一采用 `tarfile.open(..., "w:gz", compresslevel=3)` 替代默认级别 9；凡 `> 4 MiB` 的实验制品与 `_preflight/*.tar.gz` 均采用 1 MiB 分块流式计算 SHA-256 并通过 `tar.addfile(info, fileobj)` 流式写入，**严禁 `read_bytes()` 全量读入内存**。
2. **宽表流式生成器内存上限**：`cluster_metrics_mirror.py` 按时间桶流式迭代数据库游标并逐行写入 `gzip.GzipFile`，Python 堆内存峰值增量严格控制在 **`< 64 MiB`**（`tracemalloc` 测量口径，不含 SQLite page cache）。
3. **`dry_run` 零全扫毫秒级估算**：导出预览严格禁止全表物化或读取文件内容，改为依赖既有索引 `idx_node_telemetry_raw_ts(ts_ns)` 与 `idx_run_progress_exp(experiment_id, ts_ns)` 执行索引 `COUNT(*)` × 单行压缩经验字节系数 + `os.stat().st_size` 累加制品体积，目标响应时延 **`50ms–200ms`**，允许体积估算误差 `±15%`。
4. **`stage` 两阶段流式落盘与单遍扫包**：接收 HTTP 流时流式落盘并同步算 `archive_sha256`（受 `1 GiB` 上限保护，落盘完成即比对去重短路）；非重复包仅对暂存文件执行**一次顺序流式扫描**完成 `header.json` 解析、四重限制校验与 `manifest.json` 全量 SHA-256 核验，全过程不将归档或单文件全量读入内存。

### 4.4 两阶段原子导入与 SQLite 增量迁移（`008_mirror_batches_and_instance_metrics.sql`）

```sql
-- 008_mirror_batches_and_instance_metrics.sql
-- 1. 镜像导入批次注册表（幂等去重 + B 机多时间切片单激活约束 + 落盘目录记录）
CREATE TABLE IF NOT EXISTS mirror_batches (
    batch_id TEXT PRIMARY KEY,
    source_export_id TEXT NOT NULL DEFAULT '',
    archive_sha256 TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL DEFAULT '',
    bundle_label TEXT NOT NULL DEFAULT '',
    schema_version TEXT NOT NULL DEFAULT 'inferbench.mirror.v2',
    profile TEXT NOT NULL DEFAULT 'standard',
    artifact_dir TEXT NOT NULL DEFAULT '',
    source_generated_at TEXT NOT NULL DEFAULT '',
    imported_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    domains_json TEXT NOT NULL DEFAULT '[]',
    summary_json TEXT NOT NULL DEFAULT '{}',
    cluster_state_json TEXT NOT NULL DEFAULT '{}',
    analysis_summary_json TEXT NOT NULL DEFAULT '{}',
    warnings_json TEXT NOT NULL DEFAULT '[]'
);

-- 2. Upload-Once 导入暂存状态与 24h 幂等结果表
CREATE TABLE IF NOT EXISTS mirror_import_stages (
    staged_token TEXT PRIMARY KEY,
    archive_sha256 TEXT NOT NULL,
    filename TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'staged'
        CHECK (status IN ('staged', 'committing', 'committed', 'expired')),
    expires_at TEXT NOT NULL,
    result_json TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- 3. 分实例高维指标汇总持久表（与 summary.csv 对齐，覆盖 prefill / decode / 投机解码）
CREATE TABLE IF NOT EXISTS mirror_instance_metrics_summary (
    batch_id TEXT NOT NULL REFERENCES mirror_batches(batch_id) ON DELETE CASCADE,
    service_id TEXT NOT NULL DEFAULT '',
    service_name TEXT NOT NULL DEFAULT '',
    instance_id TEXT NOT NULL DEFAULT '',
    node_id TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT 'unified',
    model TEXT NOT NULL DEFAULT '',
    engine TEXT NOT NULL DEFAULT '',
    card_count INTEGER NOT NULL DEFAULT 0,
    card_ownership TEXT NOT NULL DEFAULT 'node_fallback'
        CHECK (card_ownership IN ('exclusive', 'shared', 'node_fallback')),
    window_start_ns INTEGER NOT NULL DEFAULT 0,
    window_end_ns INTEGER NOT NULL DEFAULT 0,
    prompt_tokens_total INTEGER,
    generation_tokens_total INTEGER,
    cached_tokens_total INTEGER,
    total_tokens_total INTEGER,
    input_tok_s_avg REAL,
    input_tok_s_peak REAL,
    output_tok_s_avg REAL,
    output_tok_s_peak REAL,
    output_tok_s_per_gpu_avg REAL,
    goodput_tok_s_per_gpu_avg REAL,
    spec_accept_rate REAL,
    hbm_used_gib_peak REAL,
    hbm_pct_avg REAL,
    hbm_pct_peak REAL,
    kv_cache_pct_peak REAL,
    ttft_p50_ms REAL,
    ttft_p95_ms REAL,
    tpot_p95_ms REAL,
    engine_ttft_win_avg_ms REAL,
    engine_tpot_win_avg_ms REAL,
    engine_prefill_time_avg_ms REAL,
    engine_decode_time_avg_ms REAL,
    retracted_delta INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, service_id, instance_id, node_id, role)
);

-- DB 级强制至多一个激活镜像批次
CREATE UNIQUE INDEX IF NOT EXISTS idx_mirror_batches_single_active
    ON mirror_batches(is_active) WHERE is_active = 1;
CREATE INDEX IF NOT EXISTS idx_mirror_batches_imported ON mirror_batches(imported_at DESC);
CREATE INDEX IF NOT EXISTS idx_mirror_import_stages_status ON mirror_import_stages(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_mirror_inst_metrics_batch ON mirror_instance_metrics_summary(batch_id, service_id, role);
```

注：
- **B 机落盘目录布局**：按 §4.2 四步崩溃安全协议，解压制品先落盘并 `os.replace` 至 `artifacts/_mirrors/<batch_id>/`（路径写入 `mirror_batches.artifact_dir`），再执行单一 SQLite 事务提交（同步更新 `mirror_import_stages` 续期 24h 并置空 `file_path`），成功后尽力删暂存 `.tar.gz`，失败则回滚 DB 并删批次目录、保持暂存 `.tar.gz` 完好可重试。
- `node_telemetry_raw`（`engine_generation_tokens_total`、`per_instance_json`）与 `node_telemetry_rollup`（Token 增量及速率列）通过 `sqlite_repo.py::_ensure_column()` 随 `008` 幂等补齐，不修改 `003_control_telemetry.sql`。
- 异步导出任务持久化与启动僵尸任务收口复用 `001_init.sql` 既有的 `control_exports` 表。

---

## 五、REST API 与对称 CLI 契约

### 5.1 统一镜像路由契约（`/v1/mirrors/*`）

| 方法与路径 | 功能说明 | 关键参数、状态码与响应要点 |
| :--- | :--- | :--- |
| `POST /v1/mirrors/export` | 创建全维镜像导出或 `dry_run` 实时预览 | Query: `async=true\|false`；Body: `MirrorExportRequest`。**组合规则**：`dry_run=true` 时忽略 `async` 强制同步返回 `200` 预览（四域计数、实例数、预估字节数 ±15% 与命中实验简表）；`auto_redact=false` 命中密钥返回 **`422`**（`error_code: "SECRET_LEAK_BLOCKED"`） |
| `GET /v1/mirrors/exports/{export_id}` | 轮询异步打包进度与结果 | 返回 `export_id`、`status`（`running\|completed\|failed`）、`progress_pct`、`stage_label`、`started_at`、`updated_at`、`error_code`、`error_message`、`sha256`、`size_bytes`、`download_url` |
| `GET /v1/mirrors/exports/{export_id}/download` | 流式下载 `.tar.gz` 镜像包 | `FileResponse`，附 `X-Mirror-SHA256` 响应头 |
| `POST /v1/mirrors/import/stage` | **Upload-Once 单次流式上传与预检** | 流式落盘（超 `1 GiB` 返回 `413`）+ `archive_sha256` 去重短路（命中重复包返回 **`200 OK`** 及 `{status:"duplicate", already_imported:true, duplicate_of_batch_id, staged_token:null}` 并即时删档）+ 单遍扫包验签；新包成功 `200` 返回 `staged_token`、`expires_at`（30min）与四域预检摘要；损坏/验签失败 `422` 并即时删档 |
| `POST /v1/mirrors/import/commit` | **凭 `staged_token` 原子提交导入** | Body: `{staged_token, conflict_policy: "skip"\|"overwrite"\|"error", restore_cluster_state, restore_metrics, auto_analyze}`；重复提交从 `mirror_import_stages.result_json` 幂等返回原结果；过期 `410 Gone`；冲突 `409`（回滚并回退状态至 `staged`） |
| `DELETE /v1/mirrors/import/stage/{token}` | 放弃暂存并即时释放磁盘 | `204 No Content`（不存在或 `status == 'committed'` 均返回幂等 `204`，且 **`committed` 态不删除 24h `result_json` 幂等缓存**；若处于 `committing` 返回 `409`） |
| `GET /v1/mirrors` | 查询本机导出（含 `running` 态）与已导入批次列表 | Query: `kind=all\|export\|import`, `limit=50`；响应信封 `{ items: [...] }`，每项统一内联 `kind`、`id`、`status`（`running\|completed\|failed`）、`progress_pct`、`stage_label`、`started_at`、`updated_at`、`error_code`、`error_message`、`bundle_label`、`size_bytes`、`sha256`、`is_active`，避免刷新续轮询 N+1 |
| `POST /v1/mirrors/batches/{batch_id}/activate` | B 机切换当前激活的集群态势时间切片 | 事务内先清旧激活位再置新 `is_active=1`（受 DB 部分唯一索引兜底） |
| `GET /v1/mirrors/batches/{batch_id}/metrics/instances` | 后端分页查询分实例高维指标汇总（含 Token 产出） | Query: `service_id`, `node_id`, `role`, `q`, `sort`, `page=1`, `page_size=50`（**硬上限 `1 <= page_size <= 200`**）, `format=json\|csv`。**`sort` 严格校验列名白名单**（`hbm_pct_peak`, `input_tok_s_avg`, `output_tok_s_avg`, `output_tok_s_peak`, `output_tok_s_per_gpu_avg`, `spec_accept_rate`, `ttft_p95_ms`, `tpot_p95_ms`, `engine_ttft_win_avg_ms`, `engine_tpot_win_avg_ms`, `generation_tokens_total`, `kv_cache_pct_peak`, `retracted_delta`），非法值返回 `400` |
| `GET /v1/mirrors/batches/{batch_id}/metrics/instances/{instance_id}/series` | **按需懒加载单实例时序曲线** | Query: `service_id`, `node_id`, `role`, `from_ns`, `to_ns`, `max_points=300`（上限 `1000`）；优先查落库 `node_telemetry_raw` + `run_progress_samples`，缺失时直接流式扫描 `mirror_batches.artifact_dir/metrics/instance_metrics_wide.jsonl.gz`，按 `ts_ns` 等宽时间桶降采样（**桶聚合算子**：`*_peak*` / `*_p95*` / `engine_kv_cache_usage_pct` 取 `max`，`*_win_avg*` / `output_tok_s*` 取 `avg`，全 `null` 桶保持 `null`），返回 `{ batch_id, service_id, instance_id, node_id, role, points: [{ ts_ns, ttft_p95_ms, engine_ttft_win_avg_ms, tpot_p95_ms, engine_tpot_win_avg_ms, inst_hbm_peak_pct, engine_kv_cache_usage_pct, output_tok_s, output_tok_s_per_gpu }] }` |
| `GET /v1/health`（`app.py`） | 探活与权威运行模式识别 | 返回 `runtime_mode: "online" \| "offline"` 与 `active_mirror_batch` |

### 5.2 对称 CLI 命令族（`inferbench mirror`）
```bash
inferbench mirror export --out ./w52_mirror.tar.gz
inferbench mirror export --mode cluster_metrics_only --metrics-window 24h --label "W52-日常水位"
inferbench mirror export --study STU-1222 --profile lightweight
inferbench mirror inspect ./w52_mirror.tar.gz
inferbench mirror import ./w52_mirror.tar.gz [--conflict-policy skip] [--no-analyze]
inferbench mirror list
```

---

## 六、Clean Architecture 代码落点、PR 路线与结构化测试矩阵

严格遵守 `interfaces → application → ports → domain ← adapters` 依赖方向与单文件 `≤ 800 LOC` 门禁。

### 6.1 模块改造与清理清单

| 阶段 | 文件路径（仓库相对路径） | 变更类型 | 职责摘要 | LOC 预算 |
| :--- | :--- | :--- | :--- | :---: |
| **PR-1** | `inferbench/adapters/collectors/engine_prom.py` & `telemetry_assembly.py` | `[modify]` | 补采 `generation_tokens_total`、投机解码计数与原始延迟累计对（`ttft_sum_s`/`ttft_count`、`tpot_sum_s`/`tpot_count`），保留 `per_endpoint` 分实例明细 | 净增 `≤ 150` |
| **PR-1** | `inferbench/adapters/storage/migrations/008_mirror_batches_and_instance_metrics.sql` & `sqlite_repo.py` | `[new/modify]` | 新增 `mirror_batches`（含 `artifact_dir` 与单激活部分唯一索引）、`mirror_import_stages`、`mirror_instance_metrics_summary`（含 `prefill`/投机解码列及 `card_ownership DEFAULT 'node_fallback'`）与遥测表增量列（`_ensure_column`），启动同步收口 `control_exports` 与 `mirror_import_stages` 僵尸状态 | `≤ 280` |
| **PR-2** | `inferbench/ports/export.py` | `[modify]` | 定义 `MirrorExportScope`、`MirrorPreviewResult`、`MirrorStageResult`、`MirrorImportResult` 与 `MirrorExporterPort`/`MirrorImporterPort` | `≤ 240` |
| **PR-2** | `inferbench/adapters/export/cluster_metrics_mirror.py` | `[new]` | 打包/还原 `cluster_state/` 与 `metrics/`，流式物化分实例宽表（窗口差分延迟、Token 首点/断采/重置保护、`card_ownership` 优先级与最保守窗口降级、单实例 `goodput_tok_s` 防放大/`spec_accept_rate` 公式、按角色分组 CSV） | `≤ 650` |
| **PR-2** | `inferbench/adapters/export/mirror_exporter.py` & `mirror_importer.py` | `[new]` | 实现 `inferbench.mirror.v2` 流式分块导出（`compresslevel=3`）、OpenSSF 四重校验与 Upload-Once 四步崩溃安全提交导入（**替换并移除 `handback_v2_exporter.py` / `handback_v2_importer.py`**） | 各 `≤ 680` |
| **PR-2** | `inferbench/adapters/analysis/bundle_ingestor.py` & `warehouse_bundle.py` | `[modify]` | 原生消费 `inferbench.mirror.v2`；`warehouse_bundle.py` 升级为**三类目录白名单**：① 证据白名单（`experiments/`、`studies/`、`preflight/` → 正常入库）；② 已知镜像系统目录（`header.json`、`manifest.json`、`cluster_state/`、`metrics/` → 静默跳过）；③ 未知未登记文件（导入阶段已在 `manifest` 校验拦截；直调 CLI 时记 `ignored` + warning，不无故 `QUARANTINED`） | 净减代码 |
| **PR-3** | `inferbench/application/export_uc.py` & `import_uc.py` | `[modify]` | 支持 `dry_run`、`stage`/`commit`、`auto_analyze=true` 串联分析/证据仓与审计日志 | `≤ 220` |
| **PR-3** | `inferbench/interfaces/control_api/routes_mirrors.py`、`schemas.py`、`app.py`、`cmd_mirror.py` | `[new/modify]` | 注册 `/v1/mirrors/*` 路由（含单实例时序 `/series` 端点，替代旧 `routes_exports.py`）；在 `app.py` 的 `/v1/health` 暴露 `runtime_mode` 与 `active_mirror_batch`；新增 `inferbench mirror` CLI | `≤ 580` |
| **PR-4** | `inferbench/interfaces/web_ui/index.html`、`app-workspace.js`、`app-offline.js`、`app-studies.js` | `[new/modify]` | 新增 `#offline` 一级模块（4 张正交卡 + 可点击约定胶囊 + Upload-Once 导入 + Sticky Mirror Banner + 后端分页指标表与展开懒加载曲线），修复离线首屏路由，**移除旧 `app-export.js` 与 `runs` 顶栏按钮** | `app-offline.js ≤ 750` |

### 6.2 结构化验收测试矩阵

| 测试层 | 编号与必测边界用例 |
| :--- | :--- |
| **Unit（采集与口径精准度）** | `U-01` `engine_prom.py` 解析 SGLang/vLLM 的 `generation_tokens_total`、投机解码计数与原始延迟累计对并保留 `per_endpoint`；<br>`U-02` 延迟窗口差分：首点、`count_delta == 0`、`sum_delta < 0`、`dt_sec > max_rate_gap_sec` 一律置 `null`；<br>`U-03` Token 与投机差分：首点、`curr < prev`（Counter 重置）置 `null`，断采超窗 `*_tok_s` 置 `null`，`spec_draft_tokens_delta <= 0` 时 `spec_accept_rate` 置 `null`；<br>`U-04` `card_ownership` 单点优先级与窗口动态切换最保守降级（`node_fallback > shared > exclusive`），仅全窗 `exclusive` 允许跨实例加总显存与计算 `output_tok_s_per_gpu`；多实例聚合压测 Run 的分实例 `goodput_tok_s`/`goodput_tok_s_per_gpu` 严格置 `null`；<br>`U-05` PD 分离按 `(service_id, role)` 分组，缺失 `role` 默认 `unified` |
| **Security & Atomicity（安全、暂存状态机与事务）** | `S-01` 上传超 `1 GiB` 立即截断返回 `413` 并删临时档；`..` 路径穿越、符号链接、超条目数、超解压体积、解压比 > 100 均返回 `422` 并即时删临时档；<br>`S-02` 篡改 `header.json` 或任意文件触发 SHA-256 失败；未登记文件被拒；`auto_redact=false` 命中凭据返回 `422(error_code="SECRET_LEAK_BLOCKED")`；<br>`S-03` `staged_token` 提交成功同步续期 `expires_at = now + 24h` 并置空 `file_path`，重复 `commit`（含重启后）幂等返回原结果；对 `committed` 态调 `DELETE` 返回幂等 `204` 且保留 `result_json`；`commit` 冲突/异常回滚后删批次目录、保留暂存 `.tar.gz` 且状态回退 `staged` 允许改用 `skip` 重试；控制面重启自动收口残留 `committing`；LRU 回收绝不驱逐 `committing`；TTL 过期返回 `410 Gone`；<br>`S-04` 四步提交协议中事务注入异常时 SQLite 与 `artifacts/_mirrors/<batch_id>` 均零残留且暂存 `.tar.gz` 完好；并发 `/activate` 受 DB 部分唯一索引约束仅留唯一 `is_active = 1`；<br>`S-05` `warehouse_bundle.py` 遇 `cluster_state/`/`metrics/`/`header.json` 静默跳过，遇未知文件直调记 `ignored` + warning 不误 `QUARANTINED` |
| **Integration & Performance（API、离线闭环与性能基准）** | `I-01` `POST /v1/mirrors/export` 全路径（`dry_run=true` 忽略 `async` 同步返回 / `full` / `cluster_metrics_only` / `lightweight`）通过；<br>`I-02` 控制面重启后 `control_exports` 遗留 `running` 任务自动收口为 `status="failed"`、`error_code="SERVER_RESTARTED"`，且 `GET /v1/mirrors` 内联返回进度与错误字段；<br>`I-03` 重复上传同包 `stage` 返回 `200` 去重短路体并删档；`/metrics/instances` 校验 `page_size <= 200` 与 `sort` 白名单（非法返回 `400`）；`/instances/{id}/series` 优先落库、缺失回退 `artifact_dir` 按 `max`/`avg` 桶算子降采样返回曲线；A 机在线态默认不覆盖本地真实态势；<br>`P-01 [⏳ ACK]` PR-2 实测验证：① `compresslevel=3` vs `9` 500MB 镜像吞吐与体积；② 万级遥测行 `dry_run` P95 `50ms–200ms`；③ 宽表生成器 `tracemalloc` 峰值堆增量 `< 64 MiB`；④ `stage` 流式落盘与单遍扫包验签吞吐 |
| **E2E Web UI（交互与响应式）** | `E-01` B 机无批次登录直达 `#offline?tab=import`，有批次落历史/总览且不再误跳 `nodes`；<br>`E-02` Step 1 点「按默认约定立即导出」完整跳过 Step 2/3；点击约定胶囊直达 Step 2/3 对应控件；<br>`E-03` B 机多批次通过 Sticky Mirror Banner 切换时间切片；分实例大表分页排序流畅、展开行调 `/series` 懒加载曲线；移动端底部 Tab ≤ 5 项；`runs` 顶栏无孤立导入/导出按钮 |
