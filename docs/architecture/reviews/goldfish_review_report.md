# Goldfish Annotated Review Report

**Status:** resolved
**Target:** `docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md` (`Lines 1-342` / full file)
**Review Round:** Round 1 (4-Persona Adversarial Swarm: Zoom Out + Inventive Catalyst, Comprehension Auditor, Design Critic & Structural Auditor, Implementation Readiness & Codebase Details Auditor)
**Hard Scope Constraint:** 仅支持自 `v1.6.0` 起无缝升级，其他旧版本（`<= v1.5.x` / `.run` / 旧 `offline-kit` / 跨代 SSH 兜底通道）无需考虑。

## Summary

- **Total Consolidated Findings:** 19（去重归并自 4 位审查员原始 47 条发现）
  - **Blocker:** 9（均判定 `PROPOSE FIX`）
  - **Major:** 6（均判定 `PROPOSE FIX`）
  - **Nit:** 4（2 条 `PROPOSE FIX`，2 条 `DECLINE`）
- **ESCALATE:** 0 | **CONTEST:** 0

## Prioritized Findings & AI Suggestions

### [Issue 1] [`Zoom Out` / `Comprehension` / `Design Critic` / `Impl Readiness`] - Severity: Blocker
*   **Affected Scope:** [Lines 1-19](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L1-L19) (头部元数据 & 第 1 章)、[Lines 37-46](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L37-L46) (2.2 现状卡点)、[Lines 107-125](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L107-L125) (3.3 选包排序)、[Lines 127-160](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L127-L160) (4.1 双通道架构)、[Lines 211-225](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L211-L225) (4.2.4 旧版过渡)、[Lines 230-342](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L230-L342) (4.3-5 全文)
*   **Discrepancy Description:** 文档以 `v1.4.0 -> v1.5.0+` 为基线，保留了大量历史包袱：双通道 OTA + `ssh_fallback` 批量过渡通道、`supports_self_upgrade` 能力探测分支、旧 `.run` / `offline-kit` 安装包兼容排序逻辑、以及 `v1.4.0` 升级回归门禁。这与“仅需在 `v1.6.0` 起无缝升级、其他版本无需考虑”的硬性边界直接冲突，并徒增密码驻留内存、双轨状态机、UI 凭据折叠区等复杂度与卡点。
*   **Rationale:** 既然 `v1.6.0` 为全新统一起点且所有节点均从 `v1.6.0` 起原生内置 `/v1/self-upgrade` 与 canonical `.tar.gz` 规范，保留双通道与历史 `.run` 兼容不仅偏离需求，还会引入不必要的 SSH 批量凭据风控与测试矩阵膨胀。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 完全成立。将全文基线统一收敛为 `v1.6.0+`：移除 `ssh_fallback` 批量过渡通道、`supports_self_upgrade` 兼容分支、旧 `.run` 排序兼容与 `ssh_fallback` 表单参数；批量更新收敛为**纯免 SSH 原生 OTA 单通道**；离线节点在 `upgrade-plan` 中显式标记为 `offline`（不可纳入本批次 OTA，引导节点恢复上线后重试或复用既有单机 SSH 部署入口）。
*   **Proposed Edit:**
    *   Location: 全文基线、4.1、4.2.4、4.3、4.4、5 节
    *   Change: 适用版本改为 `v1.6.0 及以上`；删除 4.2.4 历史过渡小节与所有 `ssh_fallback` / `.run` 兼容分支；`upgrade-plan` 节点分类收敛为 `up_to_date` / `eligible` / `co_located` / `offline` / `blocked`；删除 `POST /v1/nodes/upgrade-rollouts` 中的 `ssh_fallback` 凭据字段与 `upgrade_node_tasks.channel` 枚举中的 `ssh_fallback`。

### [Issue 2] [`Zoom Out`] - Severity: Blocker
*   **Affected Scope:** [Lines 53-91](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L53-L91) (3.1 存量升级)、[Lines 165-184](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L165-L184) (4.2.1 脱离式升级器)、[Lines 211-225](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L211-L225) (4.2.4 节点分类)
*   **Discrepancy Description:** All-in-One 节点（`--mode all`，即 `INFERBENCH_IS_CONTROL_HOST=true`）的控制面与本机 Agent 共享同一个 `${INSTALL_ROOT}/current` 符号链接与 `${INSTALL_ROOT}/releases/` 目录。若批量 OTA 允许对本机同宿 Agent 触发 `bootstrap-agent.sh`，会覆盖 `current` 符号链接并执行 `releases/` 清理，直接破坏同机控制面二进制或引发竞争回滚。
*   **Rationale:** 源码中 `install-control.sh` 与 `bootstrap-agent.sh` 均操作 `${INSTALL_ROOT}/current`；All-in-One 主机在运行 `install-inferbench.sh` 时已同步完成控制面与本机 Agent 的原子切换，绝不能在批量 OTA 中再次执行独立 Agent 包覆盖。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 真实存在的高危竞争堵点。必须明确同宿节点（`is_control_host == true`）的隔离契约。
*   **Proposed Edit:**
    *   Location: 3.1 节与 4.2.4 / 4.3 节
    *   Change: 明确规定：(1) All-in-One 主机由 `install-inferbench.sh` 原子完成控制面与本机 Agent 同步升级及双健康检查；(2) 控制面 `upgrade-plan` 将 `is_control_host == true` 的节点归类为 `co_located`（同宿控制面节点，随控制面升级自动同步，默认不可勾选 OTA）；(3) Agent 端 `POST /v1/self-upgrade` 增加防呆校验：若 `INFERBENCH_IS_CONTROL_HOST=true`，拒绝执行独立自升级并返回 `409 CO_LOCATED_CONTROL_HOST`。

### [Issue 3] [`Comprehension` / `Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 228-238](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L228-L238) (4.3.1 Control Plane 新增端点)
*   **Discrepancy Description:** 4.3.1 小节标题声明“Control Plane 新增端点（均挂 `admin_dependencies`）”，但表格第 2 行 `GET /v1/nodes/agent-packages/{package_id}/download` 又写明“供 Agent 使用 `X-Cluster-Token` 流式下载”。Agent 仅持有 `X-Cluster-Token` 而不持有管理员用户 Token，若挂 `admin_dependencies` 将导致所有 Agent 下载 401/403 失败。
*   **Rationale:** 鉴权依赖直接矛盾，实现时若按标题挂错依赖会彻底阻断 OTA 链路。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 明确拆分为两类鉴权依赖，消除歧义。
*   **Proposed Edit:**
    *   Location: 4.3.1 节标题与端点表
    *   Change: 标题移除“（均挂 `admin_dependencies`）”，在端点表中新增“鉴权依赖”列：管理面 5 个端点挂载 `admin_dependencies`（写操作同时校验 `X-Actor`），而 `GET /v1/nodes/agent-packages/{package_id}/download` 单独挂载 `cluster_token_dependency`（校验 `X-Cluster-Token` + `X-Protocol-Version`）。

### [Issue 4] [`Zoom Out` / `Comprehension` / `Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 165-184](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L165-L184) (4.2.1 脱离式升级器)、[Lines 186-204](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L186-L204) (4.2.2 权限校验)
*   **Discrepancy Description:**
    1. `systemd-run` 使用了 `--property=CollectMode=inactive-or-failed`，但该属性要求 systemd `>= 236`，在 CentOS 7 / RHEL 7（systemd 219）等常见离线算力机上会直接报错退出；
    2. `deploy/systemd/inferbench-agent.service.tmpl` 配置了 `StartLimitIntervalSec=120`、`StartLimitBurst=5`、`Restart=always`、`RestartSec=3`，而 `bootstrap-agent.sh`（Lines 480-482）和 `install-control.sh`（Lines 654-659）回滚时均未调用 `systemctl reset-failed`，新版本若在 60s 内反复崩溃耗尽 5 次配额，回滚后重启旧版本会直接触发 `start-limit-hit` 永久卡死；
    3. 未明确定义 `systemd` 与 `process` 两种托管模式下的运行身份与权限预检矩阵（`INSTALL_ROOT`、`ENV_DIR`、`BIN_DIR`、`UNIT_FILE`、`WORK_DIR` 及 `systemd-run` 权限）。
*   **Rationale:** 这三点均是真实生产环境中会导致 OTA 启动失败或回滚变砖的硬堵点。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 全部在真实源码（`inferbench-agent.service.tmpl`、`bootstrap-agent.sh`、`install-control.sh`）中核实存在，必须补齐兼容性与防死锁设计。
*   **Proposed Edit:**
    *   Location: 4.2.1 节与 4.2.2 节、3.2 节
    *   Change:
        1. 移除 `--property=CollectMode=inactive-or-failed`，改为兼容 systemd 219+ 的 `systemd-run --unit="inferbench-agent-upgrade-${UPGRADE_ID}" --description="..." --no-block /bin/bash ...`，并在 `run-upgrade.sh` 结束前按需执行 `systemctl reset-failed "inferbench-agent-upgrade-${UPGRADE_ID}.service" >/dev/null 2>&1 || true`；同时在预检阶段检测 `systemd-run` 可用性（若 `systemd` 模式但无权限调用 `systemd-run`，立即 fail-closed 返回 `403 UPGRADE_PRIVILEGE_DENIED`）。
        2. 在 `install-control.sh` 与 `bootstrap-agent.sh` 的 `rollback_*` 函数中，启动旧版本服务前强制执行 `systemctl reset-failed "${SERVICE_NAME}.service" >/dev/null 2>&1 || true`。
        3. 在 4.2.2 增加“双托管模式运行身份与写权限预检矩阵”：`systemd` 模式要求 root（或具备目标路径写权限及免密 `systemctl`/`systemd-run` 权限，默认 `v1.6.0` systemd unit 以 root 运行），预检 `INSTALL_ROOT`、`ENV_DIR`、`BIN_DIR`、`UNIT_FILE`、`WORK_DIR` 写权限；`process` 模式要求当前 Agent 进程用户对 `INSTALL_ROOT`、`ENV_DIR`、`RUN_DIR`、`WORK_DIR` 具备可写权限且采用 `start_new_session=True` 脱离拉起。

### [Issue 5] [`Zoom Out` / `Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 179-184](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L179-L184) (4.2.1 状态持久化与重启闭环)、[Lines 295-296](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L295-L296) (控制面重启收敛)
*   **Discrepancy Description:** 新版本 Agent 在 `bootstrap-agent.sh` 重启服务后即刻向控制面发送首次 `/v1/nodes/register` 和心跳，但此时 `bootstrap-agent.sh` 的 60s 看门狗与清理尚未退出，外层 `run-upgrade.sh` 尚未写入 `state.json` 终态。导致首次心跳携带的 `last_upgrade` 仍处于 `installing` 非终态，进而引发控制面状态机卡死或误判。
*   **Rationale:** 经典的异步重启竞态条件：被拉起的新进程早于拉起者的善后逻辑完成。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 必须消除 `state.json` 写入时机与首次心跳之间的竞态。
*   **Proposed Edit:**
    *   Location: 4.2.1 节（状态持久化与重启闭环）与 4.2.3 节
    *   Change: 明确双保险闭环规则：(1) `bootstrap-agent.sh` 在健康看门狗通过（或回滚完成）后、退出前由 `run-upgrade.sh` 原子写入 `state.json` 终态（`succeeded` / `rolled_back` / `failed`）；(2) 控制面编排器在 `verifying` 阶段**不依赖单次首次心跳的 `last_upgrade` 终态**，而是以「心跳/探测确认 `agent_version == target_version` 且 `status == online`」作为成功主判据，并以每 3s 轮询 `GET /v1/self-upgrade/status`（超时上限 180s）补充采集 `rolled_back`、`finished_at` 与 `output_tail`；若检测到 `state.json` 终态为 `rolled_back`/`failed` 或超时，则立即转入对应终态。

### [Issue 6] [`Zoom Out` / `Comprehension` / `Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 93-105](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L93-L105) (3.2 控制面升级前置门禁与 SQLite 热备回滚)
*   **Discrepancy Description:**
    1. 门禁仅检查 `GET /v1/experiments` 的 `running` 状态，遗漏了进行中的 `upgrade_rollouts`、`deploy-agent` 异步任务以及异步导出任务，且未说明控制面端口无响应/进程已死时的门禁语义；
    2. 在旧控制面仍在运行接收写入时执行 `sqlite3.Connection.backup()`，之后才停止旧控制面，备份与停服之间存在写入窗口；若新版本启动失败触发回滚，该窗口内的新增数据将丢失。
*   **Rationale:** 存量控制面升级是高频运维动作，必须保证零误杀且零数据丢失。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 严格调整升级顺序并引入统一只读就绪端点，即可彻底消除写入窗口与遗漏任务。
*   **Proposed Edit:**
    *   Location: 3.2 节
    *   Change:
        1. 新增控制面只读端点 `GET /v1/system/upgrade-readiness`（挂 `cluster_token_dependency`），统一返回 `running_experiments`、`active_rollouts`、`active_deployments`、`active_exports` 与布尔字段 `ready`；
        2. 明确门禁降级语义：若旧服务进程存活但接口超时/5xx，默认 fail-closed（退出码 `3`，需 `--force-restart-running` 放行）；若旧服务已停止（无运行进程），跳过门禁直接继续；
        3. 调整控制面切换顺序为严格 5 步：**① 在途任务门禁 → ② 停止旧控制面进程（确保零新写入）→ ③ 对静态库执行 `sqlite3.Connection.backup()` 热备 `inferbench.db`、`telemetry.db` 并同步备份 `users.json` 至 `${STATE_DIR}/backups/pre-upgrade-${OLD_VERSION}-${TS}/` → ④ 原子切换 `current` 软链并启动新控制面 → ⑤ 60s 版本级健康看门狗（失败则停新服、校验并恢复备份库与 `users.json`、清理 `-wal`/`-shm`、`systemctl reset-failed` 后重启旧服）**。

### [Issue 7] [`Zoom Out` / `Comprehension` / `Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 186-204](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L186-L204) (4.2.2 白名单校验)、[Lines 230-250](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L230-L250) (4.3.1 / 4.3.2 接口契约)
*   **Discrepancy Description:**
    1. `POST /v1/self-upgrade` 缺少同节点并发互斥锁与 `upgrade_id` 幂等语义（若网络超时重试或两个 rollout 同时触发，可能并发启动两个 `bootstrap-agent.sh` 互相覆盖）；
    2. `upgrade_id` 与 `package_id` 直接用于拼接目录/URL 路径，未声明严格字符集校验以防路径穿越；
    3. 控制面缺少跨 rollout 的节点互斥规则（同一节点同时被两个 rollout 选中）及 `Idempotency-Key` 冲突语义（相同 key + 不同 payload 返回什么）。
*   **Rationale:** 并发控制与路径防穿越是 OTA 安全与幂等的底线。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 补齐 `flock` 文件锁、正则白名单校验与控制面幂等/互斥语义。
*   **Proposed Edit:**
    *   Location: 4.2.2 节与 4.3.1 / 4.3.2 节
    *   Change:
        1. 路径参数强正则校验：`upgrade_id` 必须匹配 `^upg_[a-z0-9]{12,32}$`，`package_id` 必须匹配 `^[a-f0-9]{16}$`（不匹配返回 `422 INVALID_IDENTIFIER`）；
        2. Agent 端采用 `${WORK_DIR}/upgrades/.upgrade.lock`（`fcntl.flock` 非阻塞排他锁）+ `state.json` 幂等检查：相同 `upgrade_id` 重试直接返回 `202`（附当前状态）；不同 `upgrade_id` 且锁被占用（或存在活跃升级进程）返回 `409 UPGRADE_IN_PROGRESS`；
        3. 控制面 `POST /v1/nodes/upgrade-rollouts`：同 `Idempotency-Key` + 相同规范化请求体返回原 `rollout_id`（`200`）；同 `Idempotency-Key` + 不同请求体返回 `409 IDEMPOTENCY_CONFLICT`；若目标节点中存在已被另一活跃 rollout（`status in ('running','paused')`）占用的节点，返回 `409 NODE_UPGRADE_IN_PROGRESS` 并列出冲突 `node_id`。

### [Issue 8] [`Comprehension` / `Impl Readiness`] - Severity: Blocker
*   **Affected Scope:** [Lines 252-296](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L252-L296) (4.3.3 SQLite Schema & 重启收敛)、[Lines 301-342](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L301-L342) (4.4 CLI & 第 5 章实施计划)
*   **Discrepancy Description:** 存在 5 处会导致实现阶段直接阻塞或违反仓库红线的代码接线缺口：
    1. `006_upgrade_rollouts.sql` 遗漏了 `nodes.draining_rollout_id` 字段定义及 `upgrade_node_tasks` 上的 `UNIQUE(rollout_id, node_id)` 约束；控制面重启收敛仅处理 `verifying`/`installing`，遗漏 `draining` 与 `downloading` 态导致节点永久滞留 `draining`；
    2. 缺少 rollout 与 node_task 的完整状态机转移表、`succeeded + skipped` 终态判定、`failure_threshold` 计数口径、`pause`/`resume`/`cancel`/`retry-failed` 精确行为以及 Agent 返回 `409 AGENT_BUSY` 时的控制面处理；
    3. `inferbench/adapters/storage/sqlite_repo.py` 并非自动扫描目录，而是在 `_init_schema()` 中显式逐个执行 `_MIGRATION_001`..`_MIGRATION_005`，必须明确登记 `_MIGRATION_006` 并在 `upsert_node()` / `_row_to_node()` 中读写 `draining_rollout_id`；
    4. `inferbench/adapters/packaging/offline_kit_builder.py` 的 `CONTROL_PLANE_REQUIRED_PATHS`（Lines 75-118）未包含 `app-upgrade.js`、现有 `005_inference_service_routing_fields.sql` 与新增 `006_upgrade_rollouts.sql`，打包时会直接漏文件；
    5. `inferbench/interfaces/cli/cmd_api.py` 当前已达 614 行（受控上限 800 行），直接把 4 个升级子命令塞入其中极易突破 800 行红线。
*   **Rationale:** 以上 5 点均直接核对自仓库源码，不写清会导致 Phase 1-3 出现打包缺文件、迁移不执行、状态机卡死与 LOC 门禁失败。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 在 4.3.3 节与第 5 章中逐项显式补齐契约与文件清单。
*   **Proposed Edit:**
    *   Location: 4.3.3 节、4.2.3 节与第 5 章 Phase 1-3
    *   Change:
        1. `006_upgrade_rollouts.sql` 增加 `UNIQUE(rollout_id, node_id)`；在 `sqlite_repo.py` 中显式注册 `_MIGRATION_006`，并通过 `_ensure_column("nodes", "draining_rollout_id", "TEXT NOT NULL DEFAULT ''")` 同步更新 `upsert_node()` / `_row_to_node()`；
        2. 补齐状态机与动作语义表：`failure_threshold` 计入 `failed` + `rolled_back`（不计 `skipped`）；全部节点终态且存在 `failed`/`rolled_back` → `partial_failed`，无失败（全 `succeeded` 或 `succeeded`+`skipped`）→ `completed`；`pause` 停止新派发不中断在途安装；`cancel` 标记剩余 `pending`/`draining` 为 `cancelled` 并立即释放所有 `draining_rollout_id`；`retry-failed` 仅重置 `failed`/`rolled_back`/`skipped` 节点为 `pending` 并恢复为 `running`；Agent 返回 `409 AGENT_BUSY` 时按 `busy_policy` 处理（`skip` → `skipped`，`drain_wait` → 保持 `draining` 退避重试直至 `drain_timeout_sec`）；
        3. 重启收敛补齐全中间态：`draining` 解除排空并转 `failed`（原因 `control_restarted_during_drain`，可 `retry-failed`），`downloading` 探测 Agent `/v1/self-upgrade/status`（若无对应 `upgrade_id` 则转 `failed`，有则按真实状态续接），`installing`/`verifying` 探测 `/v1/health` + `/v1/self-upgrade/status` 收敛终态；
        4. Phase 1/2/3 显式列出更新 `offline_kit_builder.py` 的 `CONTROL_PLANE_REQUIRED_PATHS`（补齐 `005`、`006` 迁移与 `app-upgrade.js`）；
        5. Phase 3 明确将新增升级 CLI 命令拆至独立模块 `inferbench/interfaces/cli/cmd_api_upgrade.py`，在 `cmd_api.py` 轻量注册，确保 `cmd_api.py` 严格 `<= 800` LOC。

### [Issue 9] [`Zoom Out` / `Comprehension` / `Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 107-125](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L107-L125) (3.3 种子库治理)、[Lines 232-233](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L232-L233) (下载端点)
*   **Discrepancy Description:**
    1. 单个自包含 Agent 离线包体积约 300-500MB，多节点并发下载时若未明确异步分块流式传输（`StreamingResponse`）、下载超时与断点/退避重试机制，会阻塞 FastAPI 事件循环或占满控制面内存（受 `MemoryMax=2G` 限制）；
    2. `deploy/install-control.sh:181` 的 `validate_embedded_agent_bank()` 硬编码校验文件名正则 `^inferbench-agent-${arch}-[0-9]{8}\.tar\.gz$`，且 Lines 911-914 存在多余的 `cp -f "$KIT_TAR" "${INSTALL_ROOT}/kits/"`，设计文档未同步修正该正则与冗余拷贝。
*   **Rationale:** 并发 OOM 和文件名正则拒绝都是实打实的上线堵点。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 明确流式分块下载参数与 `install-control.sh` 种子库校验同步改动。
*   **Proposed Edit:**
    *   Location: 3.3 节与 4.3.1 节
    *   Change:
        1. `GET /v1/nodes/agent-packages/{package_id}/download` 使用异步文件生成器按 `1 MiB` 分块 `StreamingResponse` 输出（不加载整包入内存），支持 `Range` 断点续传；Agent 端流式边下边算 SHA-256，设置连接超时 `15s`、单次读超时 `60s`、总下载超时 `600s` 及最多 3 次指数退避重试；
        2. 同步修正 `install-control.sh` 的 `validate_embedded_agent_bank()` 校验逻辑（同时校验 `kit_manifest.json` 内 `inferbench_version` 与控制面版本一致）并移除 Lines 911-914 将大 installer 冗余拷贝至 `${INSTALL_ROOT}/kits/` 的逻辑。

### [Issue 10] [`Zoom Out` / `Design Critic`] - Severity: Major
*   **Affected Scope:** [Lines 93-105](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L93-L105) (3.2 控制面热备)、[Lines 202-204](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L202-L204) (4.2.2 磁盘空间预检)
*   **Discrepancy Description:**
    1. `deploy/install-control.sh` 完全没有磁盘空间（`df`）预检，且 Line 609 将 `BACKUP_DIR` 放在 `${TMPDIR:-/tmp}`、Lines 618-624 未备份 `users.json`；
    2. `deploy/bootstrap-agent.sh`（Line 21, 223-233）硬编码 `MIN_FREE_MIB=2048` 且仅检查 `INSTALL_ROOT`，未检查 `WORK_DIR`，Line 257 同样将 `BACKUP_DIR` 放在 `/tmp`；
    3. 文档 4.2.2 仅写“双目录均需满足安全余量”，未给出同挂载点（同 `st_dev`）与异挂载点的精确阈值公式。
*   **Rationale:** `/tmp` 为小容量 `tmpfs` 或 `WORK_DIR` 与 `INSTALL_ROOT` 位于同一分区时，缺少精确空间校验会导致解压半途写满磁盘。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 给出可精确执行的磁盘公式并将 `BACKUP_DIR` 迁出 `/tmp`。
*   **Proposed Edit:**
    *   Location: 3.2 节与 4.2.2 节
    *   Change:
        1. `install-control.sh` 与 `bootstrap-agent.sh` 均将 `BACKUP_DIR` 迁出 `/tmp`，改存至 `${STATE_DIR}/backups/` 或 `${INSTALL_ROOT}/.upgrade-backup/`（并在升级成功后按 `KEEP_RELEASES` 轮转清理）；控制面热备同步纳入 `users.json`；
        2. 精确磁盘预检公式：设目标包压缩大小为 $S$（未知时按默认 `512 MiB` 计）：若 `WORK_DIR` 与 `INSTALL_ROOT` 同设备（`st_dev` 相同），要求可用空间 $\ge \max(2048\text{ MiB},\ 3.5 \times S)$；若异设备，要求 `WORK_DIR` $\ge \max(1024\text{ MiB},\ 1.5 \times S)$ 且 `INSTALL_ROOT` $\ge \max(2048\text{ MiB},\ 2.5 \times S)$；控制面升级同样校验 `INSTALL_ROOT` 与 `STATE_DIR` 剩余空间（含 DB 备份所需 `>= 2x` 当前 DB 体积）。

### [Issue 11] [`Design Critic` / `Impl Readiness`] - Severity: Major
*   **Affected Scope:** [Lines 53-91](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L53-L91) (3.1 配置继承规则)
*   **Discrepancy Description:**
    1. `deploy/install-control.sh` 当前在 Lines 321-327 解析 `AGENT_KITS_DIR`、Lines 515-529 播种 Agent 包，之后才在 Line 535 读取既有 `control.env`——若不提前读取 `control.env`，自定义 `INFERBENCH_AGENT_PACKAGES_DIR` 会被忽略；且 Line 730 硬编码 `CONTROL_URL="http://${URL_HOST}:${CONTROL_PORT}"`、Lines 812-824 覆盖 `dsh-client.env`；
    2. `deploy/bootstrap-agent.sh` Line 12 在解析 CLI 参数前即赋默认值 `NODE_ID="$(hostname -s)"`，导致无法区分默认主机名与用户显式 `--node-id`；Line 27/605 硬编码 `SCHEME="http"`，若存量 `agent.env` 使用 `https://` 或反代路径会被破坏。
*   **Rationale:** 这些是源码中已存在的具体顺序与硬编码缺陷，设计文档必须在 3.1 节显式点出改造要点。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 准确命中源码行级缺陷，直接补充进 3.1 节改造约束。
*   **Proposed Edit:**
    *   Location: 3.1 节
    *   Change: 明确要求：(1) `install-control.sh` 将既有 `control.env` 读取前置到 `AGENT_KITS_DIR` 解析与种子库播种之前，完整保留 `INFERBENCH_ADVERTISED_CONTROL_URL`（含 `http`/`https` scheme 与路径，不硬编码 `http://`），且继承 `dsh-client.env` 原属组；(2) `bootstrap-agent.sh` 为全部可配置项引入 `*_EXPLICIT` 标记（避免 Line 12 提前绑定 `hostname -s`），并完整继承既有 `INFERBENCH_CONTROL_URL`（保留原有 `http`/`https` scheme 与端口/路径）。

### [Issue 12] [`Comprehension` / `Design Critic` / `Impl Readiness`] - Severity: Major
*   **Affected Scope:** [Lines 186-204](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L186-L204) (4.2.2)、[Lines 241-250](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L241-L250) (4.3.2 Agent 端点)、[Lines 324-331](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L324-L331) (Phase 2)
*   **Discrepancy Description:**
    1. `NodeAgentService.__init__()`（`inferbench/interfaces/agent_api/app.py:135-155`）目前未注入也不保存 `control_url`、`install_root`、`service_manager`、`is_control_host`；
    2. `agent_api/app.py` 现有路由抛 `HTTPException(..., detail=str(exc))` 而非文档要求的 `ErrorEnvelope` JSON，且 `_auth()`（Line 829）在缺失 `X-Protocol-Version` 时默认回退到 `PROTOCOL_VERSION`；
    3. 文档未列出完整的升级错误码目录（Error Code Catalog）。
*   **Rationale:** 缺少统一错误码与依赖注入声明会导致控制面编排器无法精准区分忙节点、权限不足、校验失败、版本降级等场景。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 在 4.3.2 节与 Phase 2 中补齐构造注入字段与错误码契约表。
*   **Proposed Edit:**
    *   Location: 4.3.2 节与 Phase 2
    *   Change: 明确 `NodeAgentService.__init__` 新增注入 `control_url`、`install_root`、`service_manager`、`is_control_host`；升级路由统一返回结构化 `ErrorEnvelope`（`{error: {code, message, details}}`）并定义标准错误码表：`409 AGENT_BUSY`、`409 UPGRADE_IN_PROGRESS`、`409 CO_LOCATED_CONTROL_HOST`、`403 UPGRADE_PRIVILEGE_DENIED`、`422 INVALID_IDENTIFIER`、`422 DOWNGRADE_NOT_ALLOWED`、`422 PACKAGE_INTEGRITY_FAILED`、`507 INSUFFICIENT_DISK_SPACE`；对 `/v1/self-upgrade*` 强制校验请求头携带兼容主版本的 `X-Protocol-Version`。

### [Issue 13] [`Zoom Out`] - Severity: Major
*   **Affected Scope:** [Lines 298-315](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L298-L315) (4.4 Web UI & CLI)
*   **Discrepancy Description:** 控制面升级完成后，管理员浏览器中可能缓存旧版 `app-nodes.js` / `app-upgrade.js` / `styles.css`，导致新上线的一键批量更新弹窗异常或静态资源版本错配；同时远端客户端（如 Mac / 跳板机 CLI 与 Agent Skills）在控制面升级后若版本落后，缺少温和的版本提示。
*   **Rationale:** 静态资源缓存错配是 Web 应用原地升级后最常见的用户旅程卡点之一。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 补齐低成本缓存失效机制与 CLI 版本差异提示。
*   **Proposed Edit:**
    *   Location: 4.4 节
    *   Change: 明确：(1) 控制面渲染 `index.html` 时为静态资源注入版本查询参数 `?v=<__version__>`，并对静态 JS/CSS 响应头设置 `Cache-Control: no-cache`（配合 ETag/Last-Modified），彻底消除控制面升级后的浏览器缓存错配；(2) `inferbench api` 在发现服务端 `/v1/health.version` 与本地 CLI 版本不一致时，仅在 stderr 输出一行非阻断升级提示，不影响 JSON stdout 解析。

### [Issue 14] [`Comprehension` / `Design Critic` / `Impl Readiness`] - Severity: Major
*   **Affected Scope:** [Lines 107-125](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L107-L125) (3.3 元数据)、[Lines 180-184](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L180-L184) (4.2.1 日志脱敏)
*   **Discrepancy Description:**
    1. `offline_kit_builder.py:639` 当前在 `kit_manifest.json` 中写入的是 `"built_at"`，文档 3.3 节写 `"build_date"` 造成字段名分裂，且 `_inspect_agent_archive()`（Lines 459-500）未校验嵌入式 Agent 包与控制面版本号一致；
    2. 版本比较未说明 SemVer 2.0.0 规范化规则（`v` 前缀剥离、prerelease 如 `1.6.0-rc.1 < 1.6.0`）；
    3. `output_tail` 仅声明“脱敏”，未给出明确截断字节上限与正则脱敏规则（避免 `X-Cluster-Token` 等凭据落盘进 `state.json` 或 SQLite）。
*   **Rationale:** 细节不明确会导致构建校验失效或敏感令牌泄漏到升级日志。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 精确对齐源码字段名并给出脱敏与 SemVer 规则。
*   **Proposed Edit:**
    *   Location: 3.3 节与 4.2.1 节
    *   Change: (1) 保留既有 `"built_at"` 字段，仅新增 `"inferbench_version"` 与 `"protocol_version"`，并在 `_inspect_agent_archive()` 强制校验嵌入式 Agent 包 `inferbench_version == __version__`；(2) 明确 SemVer 2.0.0 比较规则（统一剥离前导 `v`，支持 prerelease 比较）；(3) 明确 `output_tail` 截断上限为 `4096` 字节，落盘前统一经过脱敏过滤器抹除 `INFERBENCH_CLUSTER_TOKEN`、`X-Cluster-Token`、`Authorization` 及私钥片段。

### [Issue 15] [`Zoom Out` / `Design Critic`] - Severity: Major
*   **Affected Scope:** [Lines 206-210](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L206-L210) (4.2.3 租约保护与排水)、[Lines 234-238](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L234-L238) (4.3.1 批次参数)
*   **Discrepancy Description:** 4.2.3 节定义了 `drain_wait`（默认超时 `1800s`），但未明确超时后该节点的终态（是转 `skipped` 还是 `failed`？是否计入 `failure_threshold` 触发熔断？），也未明确节点处于 `draining` 状态时的 Web UI 展示标识。
*   **Rationale:** 排空超时若误计入熔断阈值，会导致正常的长时间压测中断整个集群剩余空闲节点的滚动升级。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 补齐 `drain_timeout_sec` 超时终态与熔断口径。
*   **Proposed Edit:**
    *   Location: 4.2.3 节与 4.4 节
    *   Change: 明确：`drain_wait` 超时后自动解除 `draining_rollout_id`，节点任务转入 `skipped`（`phase_message="drain_timeout_node_still_busy"`），**不计入 `failure_threshold` 熔断计数**；Web UI 节点卡片在 `draining_rollout_id` 非空时展示「升级排空中」状态徽标。

### [Issue 16] [`Design Critic`] - Severity: Nit
*   **Affected Scope:** [Lines 100-105](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L100-L105) (3.2) & `deploy/bootstrap-agent.sh` (Lines 645-662)
*   **Discrepancy Description:** `bootstrap-agent.sh` 清理旧 release 时使用 `ls -1dt` 仅按修改时间排序，未显式保护 `PREV_TARGET`（刚切出的上一版本），若时钟异常或目录 mtime 被触碰可能误删可回滚版本。
*   **Rationale:** 2 行防呆即可杜绝误删回滚目标。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 成本极低且直接提升回滚可靠性，值得纳入 3.2 节规范。
*   **Proposed Edit:**
    *   Location: 3.2 节
    *   Change: 补充说明 `install-control.sh` 与 `bootstrap-agent.sh` 执行旧 release 清理时，始终显式豁免当前 `CURRENT_TARGET` 与上一版本 `PREV_TARGET`。

### [Issue 17] [`Impl Readiness`] - Severity: Nit
*   **Affected Scope:** [Lines 318-342](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L318-L342) (第 5 章实施计划)
*   **Discrepancy Description:** 文档将 `deploy/EGM.md`、`docs/deployment.md`、`inferbench/EGM.md` 等文档同步全部推迟到 Phase 3，若按 3 个独立 PR 合并，Phase 1/2 合并期间会违反 `AGENTS.md` 的变更同步门禁。
*   **Rationale:** 每个 PR 应当自带对应层的 EGM/文档同步，保持主干始终自洽。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 调整各 Phase 的同步归属即可消除跨 PR 漂移。
*   **Proposed Edit:**
    *   Location: 第 5 章 Phase 1 / Phase 2 / Phase 3
    *   Change: 将 `deploy/EGM.md`、`docs/deployment.md` 同步前移至 Phase 1；将 `inferbench/EGM.md` 同步前移至 Phase 2；Phase 3 聚焦 Web UI、CLI 与 Agent Skills 契约同步。

### [Issue 18] [`Zoom Out`] - Severity: Nit
*   **Affected Scope:** [Lines 195-204](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L195-L204) (4.2.2 `allow_downgrade`)
*   **Discrepancy Description:** 建议评估在 `v1.6.0` 首发时是否直接移除 `allow_downgrade` 开关以进一步简化接口。
*   **Rationale:** 可减少降级测试组合。
*   **AI Suggestion:** DECLINE
*   **Justification:** `allow_downgrade` 默认为 `false`（严格拒绝降级），仅作为管理员可控的显式回退应急开关保留；实现成本仅 1 个布尔校验，保留该能力对线上紧急回退具有实际运维价值，无需删除。
*   **Proposed Edit:**
    *   Location: N/A
    *   Change: 维持现状（默认 `false` 拒绝降级，支持显式 `true` 受控回退）。

### [Issue 19] [`Zoom Out`] - Severity: Nit
*   **Affected Scope:** [Lines 53-91](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L53-L91) (3.1 Shell 脚本)
*   **Discrepancy Description:** 建议将 `install-control.sh` 与 `bootstrap-agent.sh` 中的公共逻辑抽离到共享 Shell helper 库以减少重复。
*   **Rationale:** 减少两个脚本之间的代码重复。
*   **AI Suggestion:** DECLINE
*   **Justification:** `bootstrap-agent.sh` 会随精简 Agent 离线包独立解出并在无控制面目录的算力节点上单文件执行（如 `tar -xzf inferbench-agent-*.tar.gz deploy/bootstrap-agent.sh`）。强行引入跨文件 helper 依赖会破坏“单文件即解即跑”的存量升级体验；仅在两脚本内保持函数命名与语义对称即可。
*   **Proposed Edit:**
    *   Location: N/A
    *   Change: 维持独立可执行脚本形态，不引入外部 Shell 依赖。

## Appendix: Zero-Context Comprehension Paraphrase Notes

独立零上下文理解审查员（`Comprehension Auditor`）在不读取任何代码仓库的前提下复述了方案核心流程，并成功暴露出上述文档自相矛盾点（主要归并至 Issue 1、3、4、6、7、8、9、12、14）：
- 确认了文档整体目标清晰（存量零参数配置继承 + 免 SSH 原生 OTA 批量更新），但原稿中的 `admin_dependencies` 与 `X-Cluster-Token` 鉴权冲突、`v1.4.0 -> v1.5.0` 与 `v1.6.0` 目标范围冲突、缺少状态机转移与重启全态收敛、缺少 `upgrade_id`/`package_id` 校验与 `flock` 并发锁均已全数纳入上述 `PROPOSE FIX` 修复清单。
