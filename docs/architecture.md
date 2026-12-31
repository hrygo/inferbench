# InferBench 架构与领域不变量

InferBench 是单仓库、单发行包的分布式推理压测与实验编排系统。本文描述代码的真实分层、关键对象、状态机与安全边界；包级接口约定见 [`inferbench/EGM.md`](../inferbench/EGM.md)。

## 分层

```text
inferbench/
  domain/         纯领域：模型、策略、协议、计算器（不依赖框架与 I/O）
  ports/          结构性 Protocol：storage / transport / collector / loadgen / runner / analysis / export
  application/    用例：FleetService、PlanExperimentUseCase、AutonomousRunUseCase、AnalyzeBundleUseCase、原子实验目录
  adapters/       实现：控制/证据 SQLite、隔离镜像库、HTTP transport、Hygon/Ascend 采集器、httpx 与外部引擎、统一离线镜像导出/导入、证据 Vault/Warehouse、分析、离线包、v2 发布桥
  interfaces/     CLI、Control API（HTTP/SSE）、Node Agent API、Web UI、Agent 工具契约
```

依赖方向严格向内：`interfaces → application → domain`，`adapters` 只实现 `ports`。`tests/inferbench/test_clean_architecture_boundaries.py` 对导入边界做了静态回归。

## 核心流程

1. **注册**：Node Agent 通过 `POST /v1/nodes/register` 或自动注册登记 `node_id`、`host_ip`、架构、加速卡厂商与数量、能力（外部压测器、监听端口）、时钟信息；随后周期心跳。心跳超过 90s 的节点由 Control Plane 收敛为 `offline`。
2. **规划**：`POST /v1/experiments/plan` 校验 `ExperimentSpec`（stage、profile、engine、load_mode、target_urls、concurrency 等），冻结为不可变 `ExperimentPlan`（带 SHA-256 checksum），创建 `DRAFT` 实验与 `resource_version`。
3. **人工确认**：`POST /v1/experiments/{id}/confirm` 必须携带 `If-Match`（对应 `resource_version`）与 `Idempotency-Key`，并带 `X-Actor` 作者。确认动作将实验推进为 `CONFIRMED`/`RUNNING`，提交后台 job；同一幂等键重放不会重复执行。
4. **无人值守执行**：`AutonomousRunUseCase` 按阶段推进：获取独占租约 → 预检 → 发压 → 采样遥测 → 归一化 → 门禁判定 → 重试/熔断/终止。租约到期由看门狗回收并释放遗留进程组。
5. **导出与离线镜像**：`POST /v1/mirrors/export` 以单一 `inferbench.mirror.v2` 格式流式导出集群态势、遥测、分实例指标、实验/Study 与预检证据；`/v1/mirrors/import/stage` + `/commit` 以 Upload-Once 原子导入到每批次独立的只读 `mirror.db`，不写入生产节点/服务/拓扑/遥测表；导入的实验与 Study 以只读 `origin=imported` 记录关联批次。
6. **离线证据与发布**：系统内置完整离线分析与证据仓能力，并对 `inferbench.mirror.v2` 归档提供只读分析、双批次对比与证据入库；`warehouse ingest` 先将原始归档放入受限隔离区，再把白名单解析并脱敏后的观测、逐轮指标和派生结果写入 Vault 与 SQLite WAL Warehouse；`publication export` 从不可变修订生成 `tuning-evidence-publication/v2` 有界摘要。兼容 `inferbench analyze` 继续产出离线审计报告，但不承载台账事实。
7. **多臂 Study**：`/v1/studies` 与 `inferbench study ...` 支持声明式 Track/Wave/Arm 规格、静态校验、逐臂 Gate-0 Preflight、`WAITING_GATE` 的 `gate_token` 握手与 `auto_resume_if_idle` 稳定指纹轮询、S4 摸顶验证、三态可比性/豁免、Ghost Pareto Overlay、Finals 与两阶段幂等 `seal → publish` / `rollback`。Study 状态机、租约释放、审计与 `study_arm_runs` 持久化由 `application/study_*.py` 与 `adapters/storage/study_sqlite_repo.py` 协作，`routes_studies.py` 负责 HTTP 契约。

**远程 Agent 接入**：Control Plane 通过 `GET /v1/agent/manifest`、`GET /v1/agent/agents-md`、`GET /v1/agent/skills/{name}`、`GET /v1/agent/tool-contract` 与 `GET /v1/agent/bundle` 分发 Agent Skills 与工具契约。任意具备 HTTP 能力的 Agent 只需 Control Plane 地址与使用者自己的个人 Token（`INFERBENCH_TOKEN`，请求头 `X-Cluster-Token` 或 `Authorization: Bearer`）即可执行，无需本机安装 `inferbench` CLI；控制面按 Token 解析显示名并归属实验创建人、规划占用与租约。管理员与 Control Plane → Node Agent 服务认证继续使用 `INFERBENCH_CLUSTER_TOKEN`。

## 实验状态机

```text
DRAFT ──confirm──► CONFIRMED ──► RUNNING ──► COMPLETED
  │                    │             ├──► FAILED
  └──abort─────────────┴─────────────┴──► ABORTED
```

- 终态（`COMPLETED` / `FAILED` / `ABORTED`）没有出边；`FAILED` 的阶段可重试回到 `RUNNING`。
- 状态迁移集中在 `inferbench/domain/protocol.py` 的 `EXPERIMENT_TRANSITIONS` 与 `STAGE_TRANSITIONS`；非法迁移直接抛错。
- 每个实验有单调 `resource_version`；所有写入在 SQLite 事务中校验预期版本，冲突返回 409（`OptimisticLockError`）。
- 协议版本为 `1.0`：要求主版本一致、次版本向后兼容（`is_protocol_compatible`）。

## 舰队与租约

- `Node`：`node_id`、`hostname`、`host_ip`、`arch`、`vendor`、`accelerator_count`、`status`、`capabilities`、`last_heartbeat_at`、`clock_skew_ms`、`resource_version`。
- 心跳默认每 10s（可配）；`last_heartbeat_at` 超过 `NODE_HEARTBEAT_TIMEOUT_SEC (90s)` 即 `offline`。
- 时钟漂移 > `CLOCK_SKEW_WARN_MS (100ms)` 在规划/预检阶段给出警告或拦截。
- 租约 `Lease` 以 `node_id` 为唯一：同一时刻只能有一个实验的 stage 持有节点租约；冲突返回 409 `LeaseConflictError`。续租、过期回收与 `wait` 语义详见 `application/fleet.py` 与 `interfaces/control_api/service.py`。
- 所有 Node Agent 路由除健康检查外都需要 `X-Cluster-Token`（恒定时间比较）与 `X-Protocol-Version`。

## 存量升级与 Agent 批量 OTA

控制面与 Agent 的存量原地升级和免 SSH 批量 OTA 复用同一套分层边界：`domain/upgrade.py`（状态枚举与聚合）、`domain/versioning.py`（SemVer 2.0.0）、`application/agent_upgrade*.py`（规划与批次状态机）、`adapters/storage/sqlite_repo.py`（`007_upgrade_rollouts.sql` + CAS 排空）、`interfaces/control_api/*`（管理端路由与独立包下载 Router）、`interfaces/agent_api/self_upgrade*.py`（Agent 自升级）与 `deploy/*.sh`（安装器与看门狗）。

### 控制面五步升级链路

1. **门禁（fail-closed）**：`install-control.sh` 先做 `INSTALL_ROOT` / `STATE_DIR` 双目录磁盘预检，再用旧 `OLD_CONTROL_PORT` + `OLD_CLUSTER_TOKEN` 调用 `GET /v1/system/upgrade-readiness`（`cluster_token_dependency` 常量时间比对原始管理员 Token，拒绝个人 Token）。存在在途实验 / 活跃升级批次 / 活跃部署 / 活跃导出或探测失败时退出码 3；只有显式 `--force-restart-running` 才放行。
2. **武装并停旧服**：置 `ROLLBACK_ARMED=1` 并在停服后验证原始 PID（不依赖可能被 manager 删除的 PID 文件）已退出或为 zombie 且 systemd unit 非 active；否则拒绝做静态快照。
3. **静态快照**：以 `0700` / `umask 077` 在 `<state-dir>/backups/pre-upgrade-<old_version>-<ts>/` 用 `sqlite3.Connection.backup()` 备份 `inferbench.db` 与 `telemetry.db`，同步快照 `users.json`、`control.env`、`dsh-client.env`、unit、`bin/*`、`run/*` 与存在的 `agent.env`，清单校验后置 `BACKUP_COMPLETE=1`。
4. **原子切换**：切换 `current` 置 `CURRENT_SWITCHED=1` 并启动新控制面。
5. **版本看门狗**：60s 内要求 `/v1/health` HTTP 200 且 `status == "ok"`、`version == inferbench_version`；失败按 `BACKUP_COMPLETE` / `CURRENT_SWITCHED` 分阶段回滚（`systemctl reset-failed` 防 `start-limit-hit`，清理 `-wal`/`-shm`，恢复快照）。成功后执行或延迟执行 Agent 种子库写入与旧包轮转（保护 `current` 与 `PREV_TARGET`）。

All-in-One 共享 `${INSTALL_ROOT}/current`，通过 `<state-dir>/backups/` 的 `0600` handoff 文件让控制面 `--defer-finalize`、本机 Agent `--co-located-with-control`（禁独立回滚/清理）与 `--finalize-handoff` / `--rollback-handoff` 完成跨进程原子事务。独立 Agent 的 `bootstrap-agent.sh --upgrade` 保留原 `node_id` / 工作目录并持久化实例路径，本机健康探测固定明文 `http://127.0.0.1:<agent_port>/v1/health`，与远端 `control_url` 协议解耦。

### Agent 原生 OTA 数据流

```text
GET  /v1/nodes/upgrade-plan
        → 分类 eligible / up_to_date / ahead / co_located / offline / blocked + busy
POST /v1/nodes/upgrade-rollouts (X-Actor + Idempotency-Key)
        → AgentUpgradeService.create_rollout → upgrade_rollouts + upgrade_node_tasks
        → worker: advance_rollout → _start_task
              → POST http(s)://<node>/v1/self-upgrade  (X-Cluster-Token + X-Protocol-Version)
                    → NodeAgentSelfUpgrade.start: 同步预检 + 落盘 state.json(downloading) → 202
                    → 异步下载 /v1/nodes/agent-packages/{package_id}/download (1 MiB 分块, Range, 禁重定向)
                    → SHA-256 + kit_manifest 校验 → 二次租约/任务复核 → 脱离升级器
                    → 60s 看门狗 → state.json(succeeded / rolled_back / failed)
              → 控制面每 3s 轮询 /v1/self-upgrade/status + 心跳/health 版本确认收敛终态
```

- **全局单向锁序（Agent）**：`_upgrade_lock → _watchdog → _jobs_lock`；`_stop_job()`、watchdog 回调与 `shutdown()` 不得获取 `_upgrade_lock`，避免死锁反转。`acquire_lease()` 与 `start_local_bench()` 在锁内检查 `_upgrade_in_progress`（拒绝 `409 UPGRADE_IN_PROGRESS`），异步拉起升级器前再做一次租约/任务复核（不空则 `failed/AGENT_BUSY`）。
- **同 `upgrade_id` 幂等**：`POST /v1/self-upgrade` 在持锁后优先比对 `state.json.upgrade_id`（无论中间态还是终态均返回 `202` + 当前状态），随后才检查 `.upgrade.lock` 与活跃中间态，避免网络重试变成 `409`。
- **崩溃收敛**：Agent 启动时若无进程持有 `.upgrade.lock`，`downloading` → `failed/AGENT_RESTARTED_DURING_DOWNLOAD`，`installing` → 版本匹配则 `succeeded` 否则 `failed/AGENT_RESTARTED_DURING_INSTALL`。控制面重启由 `reconcile_orphaned_upgrade_rollouts()` 处理 `draining` / `downloading` / `installing` / `verifying` 与 `cancelling` 批次。
- **CAS 排空**：`acquire_node_draining_rollout(node_id, rollout_id)` 条件更新 `WHERE draining_rollout_id = ''`；`release_node_draining_rollout` 以 `WHERE node_id = ? AND draining_rollout_id = ?` 精确释放；`upsert_node()` 的 `ON CONFLICT DO UPDATE` 永不覆盖 `draining_rollout_id`。`PlanExperimentUseCase` / 确认路径遇到排空节点返回 `409 NodeDrainingError`。所有任务终态都在 `_persist_task_update` 的统一钩子释放排空锁。
- **金丝雀与熔断不变量**：`canary_first` 第一批只派发 1 台；`skipped` 金丝雀自动顺延下一台 `pending`；任一 `failed`/`rolled_back` 金丝雀在本轮调度即 `paused`（`pause_reason="canary_failed"`），不得出现 `running` 死锁。`failure_threshold` 只统计 `failed` + `rolled_back`，且仅当 rollout 仍为 `running` 时生效，严禁覆盖 `cancelling`；`cancel` 先把 `pending`/`draining` 任务标为 `cancelled` 并立即释放排空锁，待在途任务全部终态后收敛为 `cancelled`；`retry-failed` 轮换 `upgrade_id`、递增 `attempt_count`。
- **安全与完整性**：Agent 只接受固定 JSON 契约与强正则 ID；下载源强绑定 `control_url` 且 `follow_redirects=False`，支持 `Range` 续传与三次指数退避；整包 SHA-256、`arch`、`role`、`self_contained`、`inferbench_version` 与协议兼容全部通过后才执行安装。升级器使用 Python `fcntl.flock(O_CLOEXEC)`（`process` 模式重启不继承锁 FD），`state.json` 原子写入且 `output_tail` 经凭据/私钥脱敏并截断至 4096 字节。同步拒绝统一扁平 `ErrorEnvelope(layer=ErrorLayer.NODE_AGENT)`；`/v1/nodes/upgrade-rollouts` 缺 `X-Actor` 返回 `422 X_ACTOR_REQUIRED`，缺 `Idempotency-Key` 返回 `422 IDEMPOTENCY_KEY_REQUIRED`。

## 发压层

- `LoadGenPort` 抽象两个正交维度：`load_mode`（`remote` / `local_agent`）× `engine`（`httpx` / `evalscope` / `sglang_bench` / `vllm_bench`）。
- `httpx` 内置发压器按职责拆分为：`httpx_engine.py`（调度与多进程分片协调）、`transport_common.py`（请求构建、warmup、因果队列与执行上下文）、`httpx_transport.py`（`httpx2` 异步流式）、`open_loop_scheduler.py`（单调开环到达调度与 `OpenLoopPacingCollector`）、`urllib_transport.py`（标准库回退）、`sse_metrics.py`（SSE 解析、usage 计费与实时滑窗）、`sse_aggregation.py`（结果聚合与多模板/双流统计）、`soak_runtime.py`（断点续跑与水位线）及 `validators.py`（可插拔校验器与评测归档），稳态时间窗与样本置信度分级位于纯领域 `domain/steady_state.py`；结果统一归一化为 `NormalizedBenchResult`。
- 24 个内置 profile（另加零压测 `env_probe` 与 `cache_cleanup`，100% MECE 映射）位于 `adapters/loadgen/profiles/`，历史别名（`soak`、`tp_quality_probe`、`prefix_cache_zipf`）仅通过 `DEPRECATED_PROFILE_ALIASES` 受控兼容并告警；`conversation_replay` 支持 JSONL/OTel GenAI trace 的确定性多轮回放，`embedding_rerank` 直连 `/v1/embeddings` 与 `/v1/rerank`，`parity` 在两侧 top-5 并集上计算对称 KL 并输出 `top5_overlap_rate`、`logprobs_coverage` 与步数缺失诊断（无可比 pair 时 KL 为 `null`），`slo_knee_point_finder` 默认 `probe_requests_per_step=20`（按 `scheduled_ttft_ms` 判定，输出 Wilson 95% CI、`low_resolution_warning` / `client_throttled_warning`；关键失败步限流时 `status="client_throttled"`，仅 `bracketed` 时 `converged=true`）且聚合统计与全轮 traces 一致；原子实验静态元数据单一真源位于 `domain/atom_registry.py`（派生路由敏感度、主 profile、必需流量模式、校验器/洞察钩子、响应捕获与 eval 归档集合），26 个原子实验（11 大类）与 8 套场景配方位于 `application/atom_catalog.py` 与 `application/atom_catalog_extended.py`；5 个 `init-spec` 预设（`application/presets.py`）统一经 `compose_experiment_spec` 生成；`env_probe` 仅允许 `auto`/`httpx`，全局显式引擎与 per-atom override 对不兼容外部引擎一律在 compose 阶段拒绝。
- 外部适配器在 `adapters/loadgen/external/`，默认离线（强制 HF 离线环境变量）；缺失的可执行文件 / 版本不匹配在 `plan` 阶段 fail-closed。
- `local_agent` 模式下 Node Agent 在受租约保护的子进程组中运行引擎，取消时级联终止整个进程组。
- 原始响应正文不进入 trace：`FORBIDDEN_TRACE_BODY_KEYS = {prompt, raw_prompt, messages, prompt_text, input_text, response_text}`。

## 节点与实验可观测性

- Node Agent 的 `TelemetrySample` 覆盖单卡明细 `cards`（`CardTelemetry`）、卡间不均衡、传感器、NIC 错误/丢包与引擎 KV/token/时延指标，主机 CPU 字段统一为 `cpu_util_pct`。
- `TelemetryRingBuffer` 保存有界窗口（默认容量 3600），`BackgroundTelemetrySampler` 由 `inferbench agent` 默认开启（默认 5s、按 `listening_ports` 与拓扑发现的引擎 `/metrics` 端点自动发现本地指标；端点归属容器 netns 时先在该 netns 内抓取，失败再回退宿主 HTTP），心跳可选附带 `latest_telemetry` 与 `sampler_status`；`/v1/processes/probe` 只返回脱敏命令行与识别到的推理参数。
- Control Plane 通过独立 SQLite WAL 库 `state_dir/telemetry.db`（`003_control_telemetry.sql`）持久化五张表：`node_runtime_snapshot`、`node_telemetry_raw`（`WITHOUT ROWID`）、`node_telemetry_rollup`（`1m` / `15m`）、`run_progress_samples` 与 `observability_events`，启用 `PRAGMA auto_vacuum = INCREMENTAL` 并按留存周期执行降采样与回收。
- `FleetObservabilityService` 周期性以 `since_ts_ns` 游标增量同步节点历史遥测、进程指纹与模型端点，执行带冷却去重的告警评估，并提供 `/v1/observability/{overview,events}`、`/v1/nodes/{node_id}/{observability,telemetry,processes}` 与采样器启停代理。HBM/RAM 告警基于相对预留地板/前一样本的新增压力，静态预占本身不触发；KV 占用告警仅在与排队/回压同时出现时触发；`card_util_imbalance_pct >= 25` 仅在阶段上下文证明成员角色对称（同一角色，非 PD/disaggregated 混部）、硬件同构且无局部分卡作用域裁剪，并且样本处于有效负载窗口（卡均利用率达到活跃阈值，或存在运行/排队请求）时告警；空闲、异构、非对称角色或缺少上下文的心跳样本不触发卡间不均衡告警；`hw_health_ok=false` 与采集器异常继续直接告警。
- 实验运行时 `AutonomousRunUseCase` 双写 `telemetry.jsonl.gz`（供脱敏分析包导出与 Warehouse 入库）与 `telemetry.db`，同时在 `REMOTE` 与 `LOCAL_AGENT` 双模式下持久化 15s 滑动窗口发压指标（`win_rps`/`win_tps`/`win_ttft_p95_ms`/`win_tpot_p95_ms`/`in_flight`）；`/v1/runs/{run_id}/telemetry` 返回统一的 `samples` / `progress_series` / `stage_bands` / `annotations` 视图并支持 `pad_sec` 前后基线扩展。

## 节点与推理拓扑

- Node Agent 的只读 `GET /v1/topology` 通过 `collect_node_topology` 采集硬件互连/NUMA、K8s 容器与监听进程，按 PID 聚合多端口单进程并解析 SGLang / vLLM / MindIE 的 TP/PP/DP/EP、PD 角色、KV 传输后端、bootstrap 端口与模型端点。
- 宿主安装的 Node Agent（非 K8s DaemonSet）通过 `crictl`/`docker` inspect 的 PID 读取 `/proc/<pid>/net/tcp` 监听端口与 `/proc/<pid>/net/fib_trie` Pod IP，把容器内推理进程合成 `InferenceServiceInstance`；引擎端口仅在容器 netns 监听时，探测会回退到容器网络命名空间内的只读 HTTP GET（`/v1/models`、`/health`、`/metrics`），并把可达的 Pod IP / hostPort 端点写入拓扑快照。
- 集群内 Node Agent 使用自身 ServiceAccount 只读列举同 namespace 的 Pods、Services 与 Endpoints；按显式 `inferbench.io/discovery-node-id` 或 Agent Pod 所在 K8s 节点认领工作负载，仅传递白名单标签/注解并对 Pod IP 发起只读探活，结果与本地容器/进程发现按 Pod+端口去重，不读取环境变量或任意 metadata。
- `ControlPlaneRegistrar` 注册时强制推送一次拓扑，后续心跳携带最后成功推送的 `topology_fingerprint`；控制面在缺少基线或指纹不一致时返回 `topology_sync_needed=true`，并按 `topology_push_every` 周期补推兜底。
- 拓扑快照按稳定主键排序后计算 SHA-256，忽略采集时间、探测耗时等易变字段；控制面规范化 loopback 端点与 bootstrap 主机为注册节点地址，避免 Pull 刷新泄漏 `127.0.0.1` 或产生无意义 revision 抖动。
- `TopologyService` 持久化最新快照、不可变 revision 与有界变更事件，并以 Union-Find 按 PD/DP 目标、共享网络与集群提示拼接全局 `InferenceClusterTopology`；`/v1/topology/{global,changes}`、`/v1/nodes/{node_id}/topology/refresh` 与 `/v1/topology/refresh-all` 暴露查询与重探。

## 安全门禁

单次结果 `evaluate_safety_gates`（全部通过才 `PASS`）：

| 门禁 | 阈值 |
|---|---|
| `error_count` | `== 0` |
| `retracted_delta` | 普通 profile `== 0`；预期驱逐实验仅记录，不判 FAIL（可显式覆盖） |
| `ttft_gt_120s_count` | `== 0`（`TTFT_HARD_TIMEOUT_MS = 120000`） |
| `hbm_peak_pct` | 动态压力 `<= 92%`（扣除基线/静态预留后占剩余显存余量；实时监控默认仅记录 `hbm_high_water` 告警不阻断，显式设置 `execution_policy.hbm_abort_pct` 才触发中止） |
| `ram_peak_pct` | 动态压力 `<= 85%`（扣除基线/静态预留后占剩余内存余量） |
| `tpot_p95_ms` | `<= 45 ms` |

`inferbench/domain/memory_policy.py` 先用阶段前实测基线 `hbm_baseline_pct` / `ram_baseline_pct` 与声明静态预留（SGLang `--mem-fraction-static`、vLLM `--gpu-memory-utilization` 推导的 `hbm_static_reserved_pct`）取最大作为占用地板，再以超出地板的新增占用除以剩余余量计算动态压力；`NormalizedBenchResult` 同时保留原始峰值与 `hbm_live_pct` / `ram_live_pct` 供 UI 说明。无预留上下文时退化为原始绝对值语义；有上下文且增长显著时保留近满容量绝对上限复核，高地板小抖动容差最多 1pp 且不超过剩余余量的 40%，避免高静态占用下 near-OOM 复核被整体关闭。静态预留本身不再触发 HBM/RAM 门禁 FAIL、P0 守卫、S1 候选失败、实时熔断或遥测告警。

`retracted_delta` 事后验收采用三态意图策略：普通 profile 默认严格 `== 0`；`kv_cache_eviction_thrash` 等预期驱逐 profile 默认只记录观测值，不因回退判 FAIL。显式 `acceptance_criteria.expected_retractions=false`（可配 `retracted_delta_max`）恢复严格阈值；单独显式提供 `retracted_delta_max` 也会启用严格有界阈值（显式 `expected_retractions=null/true` 仍按意图推导/观察）；显式 `true` 可把其他自定义驱逐实验声明为预期；Study 的 `GuardrailPolicy` 提供同名顶层三态字段（默认 `null` 按 profile 推导）。实时监控阶段对归因后的动态 HBM 压力 `>= 95%`（`HBM_LIVE_ABORT_PCT`）与 `retracted_delta > 0` 默认均为 **warn-only（各记录一次 `hbm_high_water` / `retracted_warn` WARN 事件，不中途中止压测）**，稳定静态占用不触发高水位告警；仅当显式配置 `execution_policy.hbm_abort_pct`（`70–99.9`，留空/`0` 关闭）或 `execution_policy.retracted_delta_abort_max`（`>= 0`，输入兼容别名 `retracted_abort_delta`）时才启用 `LIVE_SAFETY_GATE_TRIPPED` 中途强杀。

`ignore_acceptance_criteria` 只影响事后验收门禁判定，不关闭已显式开启的后台实时安全熔断；实际生效的 HBM/回退熔断阈值由阶段执行策略决定。

`env_probe` profile 使用独立轻量门禁 `evaluate_env_probe_gate`：只核验探活连通性（无探活错误且至少一个成功探活）、Agent 健康状态、模型探测结果（至少一个端点/模型可用）与采集器健康，不套用 HBM/RAM、TTFT/TPOT、吞吐或 `retracted_delta` 等性能/硬件验收阈值，也不因环境常驻占用或后台噪声导致预处理阶段失败。

S1 拓扑 A/B（`evaluate_s1_topology_ab`）在候选结果通过上述 `error_count` / `retracted_delta` / `ttft_gt_120s_count` / `hbm_peak_pct` 后，还要求：

- `ttft_p95_ms <= 0.85 × baseline`
- `tpot_p95_ms <= 1.15 × baseline` 且 `<= 45 ms`

失败时建议 `KEEP_BASELINE`，通过时建议 `ADOPT_CANDIDATE`。无人值守重试默认最多 2 次（退避 5s / 15s / 30s），连续失败熔断后终止实验并释放租约。

## 存储与产物

- `SqliteExperimentRepo` 使用 WAL；schema 在 `adapters/storage/migrations/`，随包发布。
- 实验、计划、run、stage、租约、节点、job、导出元数据持久化；原始产物由 `LocalArtifactStore` 落盘并哈希索引。
- 目标节点采用“规划共享占用、执行独占租约”：`plan_targets` 公开记录每个草稿的创建人与目标节点；确认运行时在状态切换前一次性获取计划内全部节点租约，冲突则保持草稿，运行期间续期全部目标节点。
- 完成后的 run 与其产物不可变；导出只读取已存在产物并生成新 manifest，不回写源数据。
- 导出前做密钥模式扫描（OpenAI key、HF token、Bearer、`X-Cluster-Token`、密码 / DSN 等）。`auto_redact=false` 且发现敏感内容时拒绝导出。

## 离线分析与契约

- `BundleIngestor` 解包 `inferbench.mirror.v2` 与兼容的旧 `handback_v2` 归档，校验 manifest 与 SHA-256，拒绝路径穿越与超限成员。
- `S0Auditor`：硬件 / 启动参数 / 拓扑只读审计；`PerfComparator`：S1 六门禁 A/B；`IntelScorer`（v2.4）：对内置统一 500 题智能题库按 8 个语义维度判分，`intel_score` 为 `round(pass_rate × 100, 2)` 的 0–100 百分制总分（无有效样本时为 `null`），区分 `passed_count` 与 `http_ok_count` 并输出 `coded_pass_rate`、`truncated_count`、`empty_content_count`、`think_tag_leak_count`、含 `total`/`passed`/`pass_rate` 的 `dimensions`、`dimension_labels`、`difficulty_breakdown`、`suite_breakdown` 与 `suite_labels`，并对代码题执行固定随机种子的隔离隐藏测试；`TPQualityTriage`：TP4 质量退化 H1–H6 根因分诊；`ReportRenderer`：Jinja2 报告。
- `LocalEvidenceVault` 把原始归档与净化内容物理分离：原始字节只进 `quarantine/`，白名单解析、秘密扫描与脱敏后的对象按 SHA-256 进 `vault/`，并提供清单校验。隔离对象不能作为周报或发布引用。
- `SqliteEvidenceWarehouse` 使用 WAL、外键与 schema 版本，保存摄入批次、逐轮文件身份、原始观测、派生分析、质量结果和不可变修订；同一基名位于不同轮次时不会被折叠。
- `PublicationBridge` 从封存修订生成严格、不超过 16 KiB、无本地路径的 `tuning-evidence-publication/v2` 文档，带域分隔摘要与 CAS 修订语义。`--portal-url` 模式把文档 POST 到周报台账；周报 PostgreSQL 只保留计划、业务裁决、负责人、采纳/回滚和机器投影，不接收原始压测包或重明细。

## 打包与部署边界

- `OfflineKitBuilder` 通过 `artifact_profiles.py:ARTIFACT_PROFILES`/`ROLE_ARCHIVE_SPECS` 支持 `x86_64` 与 `aarch64` 两阶段 canonical 打包：先构建每个架构完整独立的 `inferbench-agent-<arch>-<version>-<date>.tar.gz`，再以 `--artifact-profile installer --embedded-agent-archive <opposite>=<archive>` 构建 `inferbench-installer-<arch>-<version>-<date>.tar.gz`。installer 原样内嵌另一架构完整 Agent 的归档字节（SHA-256/size/`agent-packages/SHA256SUMS` 均核验，不嵌套解压/重压），manifest `agent_packages` 列出本机 `self` 与 opposite `embedded`；Control 安装时由 `agent_bank_export.py` 从 installer 完整 payload 现场导出本机架构 Agent 归档（与内嵌 opposite 包沿用同一版本号/日期，`kit=inferbench-agent`、`role=agent`，不携带 `agent-packages/`），再按目标版本校验两架构种子覆盖。所有正式 Linux 包均 Agent capable，并统一通过 `OFFLINE_KIT_ALLOWLIST` 携带控制面、节点代理、拓扑/可观测、离线分析、SQLite Evidence Warehouse（含 `002_benchmark_warehouse.sql`）、Vault、`publication_bridge.py`、全部 11 个 Agent Skills、根研发说明 `AGENTS.md`、运行时子集 `.agents/AGENTS.md` 与 `QUICKSTART.md`。`payload_policy.py` 只剪除 runtime/pydeps/toolchains 内 pip/ensurepip/Tk/tests 等非运行时内容，不剪除首方能力。默认 legacy offline-kit、`--emit-role-archives` 与 `--emit-run` 仅本地开发兼容，不是 Release 资产。
- `deploy/install-inferbench.sh` 统一编排 `all` / `control` / `agent` 安装并验证控制面与 Agent 注册关联。canonical Control 安装在修改状态/服务之前校验 `agent-packages/SHA256SUMS` 并自动预置 x86_64 + aarch64 两个完整 Agent 到 `INFERBENCH_AGENT_PACKAGES_DIR`，缺任一架构即 fail-closed，使异构节点可直接 `deploy-agent --arch` 选包（无需上传）。`deploy/install-control.sh`、`deploy/bootstrap-agent.sh` 与 `deploy/inferbench-service.sh` 支持 systemd/纯进程自动托管、自定义目录与非 root 安装，原子切换 `current`、生成权限 600/640 的 env 文件、做 60s 健康检查，失败自动回滚。
- 详见 [部署文档](deployment.md)。

## 测试门禁

- `tests/inferbench/`：领域 / 用例 / 适配器 / API / 状态机 / 边界 / 离线包回归，含本机临时 HTTP 与 loopback 仿真，不需要 GPU/NPU。
- `tests/inferbench/test_clean_architecture_boundaries.py` 锁定分层依赖方向。
- `tests/inferbench/test_wave10_*.py` 按端到端闭环、运维就绪、开箱流程与安全审计拆分，覆盖离线包与 Agent 技能一致性等回归；共享替身位于 `tests/inferbench/wave10_support.py`。
- `deploy/k8s/verify-k8s.sh` 是独立的 Docker Desktop K8s 多容器端到端脚本（会改动本机 `inferbench-lab` namespace，不属于单元测试）。
