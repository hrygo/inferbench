# Goldfish Annotated Review Report (Round 4)

**Status:** resolved
**Target:** `docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md` (`full file`)
**Review Round:** Round 4 (Full-Codebase Deep Audit — 新增 `inferbench-service.sh`、`inferbench-control.service.tmpl`、`ssh_deployer.py`、`routes_nodes.py`、`registrar.py`、`domain/models.py` 6 份核心源码交叉核对)
**Hard Scope Constraint:** 仅支持自 `v1.6.0` 起无缝升级，其他旧版本（`<= v1.5.x`）无需考虑。

## Summary

- **Total Consolidated Findings:** 12（去重归并自 4 位 Round 4 独立审查员；覆盖部署、状态机形式化验证、控制面 API/打包、Agent 运行时/心跳注册全链路）
  - **Blocker:** 4（均判定 `PROPOSE FIX`）
  - **Major:** 7（均判定 `PROPOSE FIX`）
  - **Nit:** 1（合并 2 处轻量对齐，判定 `PROPOSE FIX`）
- **ESCALATE:** 0 | **CONTEST:** 0 | **DECLINE:** 0

## Prioritized Findings & AI Suggestions

### [R4-Issue 1] [`R4 Shell & Systemd`] - Severity: Blocker
*   **Affected Scope:** `inferbench-service.sh:144-154`; [Line 167](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L167) (4.2.1 `run-upgrade.sh` 全周期持锁)
*   **Discrepancy Description:** `inferbench-service.sh:150-151` 启动 `process` 模式守护进程时执行 `nohup "${INSTALL_ROOT}/bin/inferbench" "$SERVICE" >> "$LOG_FILE" 2>&1 < /dev/null &`，未关闭继承的非 stdio 文件描述符。若 `run-upgrade.sh` 使用 Bash `exec 9>.upgrade.lock; flock -n 9`（默认无 `O_CLOEXEC`），新启动的长驻 `inferbench agent` 会永久继承锁 FD，导致 `run-upgrade.sh` 退出后 `.upgrade.lock` 永远无法释放，后续所有 `POST /v1/self-upgrade`、`acquire_lease()`、`start_local_bench()` 永久返回 `409 UPGRADE_IN_PROGRESS`。
*   **Rationale:** `process` 模式 OTA 升级成功即自锁死，属于真实高危堵点。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 强制使用 Python `fcntl.flock`（PEP 446 默认 `O_CLOEXEC`）并在 `inferbench-service.sh` 关闭非 stdio FD，双保险彻底根除。
*   **Proposed Edit:**
    *   Location: 4.2.1 节第 3 点 & Phase 1/2
    *   Change: 明确 `run-upgrade.sh` **禁止使用原生 Bash FD `flock`**，强制通过包内 Python `fcntl.flock`（默认 `O_CLOEXEC`）持锁并拉起子进程；同时在 `inferbench-service.sh` `start_process()` 启动 `nohup` 前显式关闭非 stdio 文件描述符。

### [R4-Issue 2] [`R4 Formal Contract`] - Severity: Blocker
*   **Affected Scope:** [Lines 190, 228, 248, 296, 311](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L190-L311) (4.2.2 / 4.2.3 / 4.3.3 `retry-failed` 与 `task_id == upgrade_id`)
*   **Discrepancy Description:** `upgrade_node_tasks` 将 `task_id` 直接复用作 `upgrade_id` 且有 `UNIQUE(rollout_id, node_id)`，而 `retry-failed` 仅将 `failed`/`rolled_back`/`skipped` 重置为 `pending` 而不轮换 `upgrade_id`。与 Agent 端 `同 upgrade_id 幂等返回 202` 冲突：若 Agent 对终态 `upgrade_id` 幂等返回旧状态，`retry-failed` 永远无法真正重试；若允许重跑，则 `succeeded` 后的 HTTP 重试会误重装。
*   **Rationale:** 形式化状态机直接矛盾，实现者无法同时满足两条契约。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 将 `task_id`（任务主键）与 `upgrade_id`（单次尝试 ID）解耦即可彻底闭合。
*   **Proposed Edit:**
    *   Location: 4.2.2 节、4.2.3 节、4.3.3 节
    *   Change: `upgrade_node_tasks` 保留 `task_id TEXT PRIMARY KEY` 与 `UNIQUE(rollout_id, node_id)`，新增 `upgrade_id TEXT NOT NULL DEFAULT ''`（满足 `^upg_[a-z0-9]{12,32}$`）与 `attempt_count INTEGER NOT NULL DEFAULT 0`；每次首次派发或 `retry-failed` 重试均生成全新的 `upgrade_id` 并递增 `attempt_count`；Agent 端对相同 `upgrade_id` 严格幂等返回 `202` 与当前状态（无论活跃态还是终态，绝不重跑已终态的 `upgrade_id`）。

### [R4-Issue 3] [`R4 Formal Contract`] - Severity: Blocker
*   **Affected Scope:** [Lines 190, 193, 264, 321](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L190-L193) (4.2.2 启动崩溃对账)
*   **Discrepancy Description:** Round 3 仅在 Agent 启动时对账 `state.json.status == "downloading"`，遗漏了 `state.json.status == "installing"`。若 `run-upgrade.sh` 在 `installing` 期间被 `SIGKILL` / OOM 或主机断电重启，`.upgrade.lock` 已释放但 `state.json` 永久停留在 `"installing"`，后续所有升级均被拒为 `409 UPGRADE_IN_PROGRESS` 且控制面重启恢复永久卡死。
*   **Rationale:** 真实断电/OOM 场景下的永久死锁。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 在启动对账中同时覆盖 `downloading` 与 `installing`。
*   **Proposed Edit:**
    *   Location: 4.2.2 节第 2 点 & 4.3.2 节
    *   Change: `NodeAgentService` 启动时若 `.upgrade.lock` 未被持有：当 `state.json.status == "downloading"` → 收敛为 `status="failed", error_code="AGENT_RESTARTED_DURING_DOWNLOAD"`；当 `state.json.status == "installing"` → 比对当前 `__version__ == state.target_version`，一致则收敛为 `status="succeeded"`，不一致则收敛为 `status="failed", error_code="AGENT_RESTARTED_DURING_INSTALL"`。

### [R4-Issue 4] [`R4 Agent & Registrar`] - Severity: Blocker
*   **Affected Scope:** `agent_api_app.py:322-337`; [Lines 104, 171, 337](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L104-L171) (3.2 / 4.2.1 健康看门狗字段)
*   **Discrepancy Description:** 文档统一写检查 `/v1/health` 的 `status=ok` 与 `version == expected_version`。但源码 `agent_api_app.py:326-330` 的 `NodeAgentService.health()` 实际返回 `{"ok": True, "node_id": ..., "agent_version": __version__, "protocol_version": ...}`，既没有 `status` 也没有 `version` 字段。
*   **Rationale:** 若按文档字段写 Agent 看门狗，100% 误判健康检查失败并触发回滚。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 显式区分控制面与 Agent 两端 `/v1/health` 实际字段。
*   **Proposed Edit:**
    *   Location: 3.2 节步骤 5 & 4.2.1 节
    *   Change: 明确区分：控制面 `/v1/health` 校验 `status == "ok"` 且 `version == expected_version`；Node Agent `/v1/health` 校验 `ok is True` 且 `agent_version == expected_version`。

### [R4-Issue 5] [`R4 Shell & Systemd`] - Severity: Major
*   **Affected Scope:** `install-control.sh:3, 426-430, 609`; `bootstrap-agent.sh:3, 257, 403-413, 468-475, 645-662`; `install-inferbench.sh:221-226`; [Lines 59-63, 97-106, 169](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L59-L106)
*   **Discrepancy Description:**
    1. `install-control.sh` 与 `bootstrap-agent.sh` 的 `EXIT` trap 不触发回滚；若步骤 2 停旧服后在步骤 3-4 中途因 `set -e` 异常退出，服务会停机不回滚；
    2. 两脚本均设 `umask 022`，新建 `${STATE_DIR}/backups/pre-upgrade-*` 与 `${INSTALL_ROOT}/.upgrade-backup/` 默认 `0755`/`0644` 全局可读，存在本地用户读取 SQLite 备份风险；
    3. `--co-located-with-control` 需显式跳过 `bootstrap-agent.sh` 的 release 解压/发布、`current` 切换、`rm -rf "$REL_DIR"` 与 `releases/` 清理；且 All-in-One handoff 文件绝不可放进 `SCRATCH_DIR`（`install-inferbench.sh:221-226` `EXIT` 会无条件删除）。
*   **Rationale:** 补齐脚本异常中断自愈与备份最小权限安全边界。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 三点均直接命中源码行级缺陷。
*   **Proposed Edit:**
    *   Location: 3.1 节、3.2 节 & Phase 1
    *   Change: (1) `install-control.sh` 与 `bootstrap-agent.sh` 引入防递归 `ROLLBACK_ARMED=1` 标记接入 `EXIT` trap（仅在 60s 健康验收通过后清零）；(2) 所有备份目录及 SQLite/配置快照采用 `umask 077` / `chmod 700`（handoff 文件 `0600` 持久化在 `${STATE_DIR}/backups/` 下直至 finalize/rollback 完成）；(3) `bootstrap-agent.sh --co-located-with-control` 显式跳过 release 解压发布、`current` 切换、`rm -rf "$REL_DIR"` 与 `releases/` 清理。

### [R4-Issue 6] [`R4 Formal Contract`] - Severity: Major
*   **Affected Scope:** [Lines 116, 176-184, 198-201, 220-227](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L176-L227) (4.2.2 & 4.2.3)
*   **Discrepancy Description:**
    1. `canary_first: true` 下若金丝雀节点进入 `skipped`（不触发熔断）或进入 `failed`/`rolled_back` 且 `failure_threshold >= 2`（未达阈值），批次会滞留 `running` 死锁；
    2. `failure_threshold` 自动熔断转 `paused` 未限定仅在 `status == 'running'` 生效，可能覆盖正在进行的 `cancelling`；
    3. 磁盘空间公式依赖压缩包体积 $S$，但 `POST /v1/self-upgrade` 入参 JSON 未包含 `size_bytes` 字段。
*   **Rationale:** 彻底消除金丝雀死锁、取消态被覆盖及磁盘公式死代码。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 三处均为精确的状态机与契约闭环补丁。
*   **Proposed Edit:**
    *   Location: 4.2.2 节第 1 点 & 4.2.3 节第 3 点
    *   Change: (1) 金丝雀节点 `skipped` 时自动顺延下一 `pending` 节点接任金丝雀（若无剩余 `pending` 则直接转 `completed`）；金丝雀节点一旦 `failed`/`rolled_back`，**无视 `failure_threshold` 数值立即熔断转 `paused`**；(2) `failure_threshold` 自动转 `paused` 仅在 `upgrade_rollouts.status == 'running'` 时生效，严禁覆盖 `cancelling`；(3) `POST /v1/self-upgrade` 入参新增 `size_bytes`（整型，供同步磁盘预检公式计算 $S$）。

### [R4-Issue 7] [`R4 Control API & Packaging`] - Severity: Major
*   **Affected Scope:** `routes_nodes.py:23-32`; `domain_models.py:127-230`; [Lines 237, 271-273, 375, 379](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L237-L273)
*   **Discrepancy Description:**
    1. `build_nodes_router()` 无条件挂载 `APIRouter(dependencies=auth_dependencies)`，未接收 `cluster_token_dependency`；直接把 `/download` 放进该 router 会误套管理员鉴权；
    2. `Node.to_dict()` 是手工字典字面量，遗漏更新会导致 `GET /v1/nodes` 不吐出 `draining_rollout_id`；`NodeCapabilities.from_dict()` 需显式定义新字段类型与安全布尔解析（避免 `bool("false") == True`）。
*   **Rationale:** 补齐路由工厂拆分与手动序列化字段，避免实现踩坑。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 精确对齐 `routes_nodes.py` 与 `domain_models.py` 源码结构。
*   **Proposed Edit:**
    *   Location: 4.3.1 节、4.3.3 节 & Phase 2
    *   Change: (1) 将 `GET /v1/nodes/agent-packages/{package_id}/download` 独立注册在 `build_agent_package_download_router(service, *, cluster_token_dependency)`（不挂 `auth_dependencies`）并接入控制面应用装配；(2) 明确同步更新 `Node.to_dict()` 输出 `draining_rollout_id`，并在 `NodeCapabilities` 明确字段类型（`service_manager: str = ""`、`install_root: str = ""`、`is_control_host: bool = False`、`co_located: bool = False`、`roles: tuple[str, ...] = ()`）与安全布尔解析函数。

### [R4-Issue 8] [`R4 Control API & Packaging`] - Severity: Major
*   **Affected Scope:** `ssh_deployer.py:109-147, 172-176`; `offline_kit_builder.py:331, 337`; [Lines 115-119](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L115-L119) (3.3 种子库与打包)
*   **Discrepancy Description:**
    1. `.package_index.json` 缓存写入未声明原子写（临时文件 + `os.replace`）及只读目录降级忽略 `PermissionError`/`OSError`，且未声明保留 `discover_agent_packages()` 既有键（`filename`/`path`/`arch`/`kind`/`size_bytes`/`mtime`）以兼容 `resolve_agent_package()`；
    2. `OfflineKitBuilder.build()`（Lines 331, 337）产物命名仍仅含日期不含版本号，同日构建 `v1.6.0` 与 `v1.6.1` 在输出目录就会先行覆盖。
*   **Rationale:** 防止并发损坏缓存索引、只读目录报错及构建期同日覆盖。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 两项均为低成本高价值加固。
*   **Proposed Edit:**
    *   Location: 3.3 节 & Phase 1
    *   Change: (1) `.package_index.json` 采用原子 `tempfile + os.replace` 写入并对只读目录 best-effort 忽略 `OSError`，同时保留 `discover_agent_packages()` 全部既有返回键；(2) `OfflineKitBuilder.build()` 产物归档命名同步纳入版本号（`{prefix}-{arch}-{version}-{ts}.tar.gz`）。

### [R4-Issue 9] [`R4 Agent & Registrar`] - Severity: Major
*   **Affected Scope:** `domain_models.py:93-124`; `agent_api_app.py:833-939`; [Lines 266-268](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L266-L268) (4.3.2 错误信封)
*   **Discrepancy Description:** 源码 `domain_models.py:94-112` 的 `ErrorEnvelope.to_dict()` 是扁平结构 `{layer, code, message, retryable, hint, trace_id}`（无外层 `error` 包装也无 `details` 字段），且 `agent_api_app.py` 现有路由均抛 `HTTPException(detail=str(exc))`。文档却写了 `{error: {code, message, details}}`。
*   **Rationale:** 与项目既有 `ErrorEnvelope` 定义分裂会导致控制面解析错位。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 直接复用仓库既有的标准 `ErrorEnvelope.to_dict()` 扁平契约。
*   **Proposed Edit:**
    *   Location: 4.3.2 节 & Phase 2
    *   Change: 明确 `/v1/self-upgrade*` 同步预检失败直接复用仓库既有 `ErrorEnvelope(layer="agent", code=..., message=..., retryable=..., hint=...).to_dict()` 通过 `JSONResponse` 返回标准扁平 JSON（控制面统一读取 `body["code"]`），不再另造 `{error: {details}}` 结构。

### [R4-Issue 10] [`R4 Agent & Registrar`] - Severity: Major
*   **Affected Scope:** `registrar.py:75-94, 137-160, 268-287`; `inferbench-agent.service.tmpl:21`; [Lines 70, 168, 245](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L168-L245)
*   **Discrepancy Description:**
    1. `inferbench-agent.service.tmpl:21` 硬编码 `EnvironmentFile=-/etc/inferbench/agent.env`，未改为模板占位符 `__ENV_FILE__`；文档也未定义 `agent.env` 中传递运行时路径的环境变量名（`INFERBENCH_INSTALL_ROOT`、`INFERBENCH_ENV_DIR`、`INFERBENCH_SERVICE_MANAGER`）；
    2. `registrar.py` 的 `build_register_payload()` 未上报 `service_manager` / `install_root`，`ControlPlaneRegistrar.__init__()` 未定义 `upgrade_status_fn` 回调，也未说明 `status == "idle"` 时心跳是否省略 `last_upgrade`。
*   **Rationale:** 缺失环境变量名、模板占位符与注册器接线会导致自定义路径节点 OTA 与心跳回传断链。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 补齐精确环境变量名、模板占位符与 `registrar.py` 接线规范。
*   **Proposed Edit:**
    *   Location: 3.1 节第 3 点、4.3.2 节 & Phase 1/2
    *   Change: (1) `inferbench-agent.service.tmpl:21` 改为 `EnvironmentFile=-__ENV_FILE__`，`bootstrap-agent.sh` 在 `agent.env` 中持久化 `INFERBENCH_INSTALL_ROOT`、`INFERBENCH_ENV_DIR`、`INFERBENCH_SERVICE_MANAGER`；(2) `registrar.py` 在 `build_register_payload()` 上报 `service_manager` / `install_root` / `is_control_host`，`ControlPlaneRegistrar.__init__()` 新增可选 `upgrade_status_fn`（由 `create_agent_fastapi_app()` 绑定至 `NodeAgentService.get_upgrade_summary()`），当 `status == "idle"` 时心跳省略 `last_upgrade`。

### [R4-Issue 11] [`R4 Agent & Registrar`] - Severity: Major
*   **Affected Scope:** `agent_api_app.py:166, 182, 628-670, 730-734`; [Lines 189-192](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L189-L192) (4.2.2 锁层次)
*   **Discrepancy Description:** `agent_api_app.py` 内部存在 `self._watchdog` 锁与 `self._jobs_lock`（`RLock`），`_stop_job()` 在 watchdog 回调中会获取 `self._jobs_lock`。文档引入 `self._upgrade_lock` 但未规定全局加锁顺序，且未说明 `start_local_bench()` 需在同一临界区内原子完成 `_upgrade_in_progress` 校验与 `self._jobs[job_id]` 注册。
*   **Rationale:** 缺少全局锁序可能导致死锁反转或注册窗口 TOCTOU。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 明确严格单向锁序即可彻底杜绝死锁。
*   **Proposed Edit:**
    *   Location: 4.2.2 节第 2 点 & Phase 2
    *   Change: 明确全局单向锁序：`self._upgrade_lock` → `self._watchdog` → `self._jobs_lock`（`_stop_job` / watchdog 回调 / `shutdown()` 严禁获取 `self._upgrade_lock`）；`start_local_bench()` 在持 `self._upgrade_lock` 期间完成 `_upgrade_in_progress` 检查与 `self._jobs[job_id] = {"status": "running", ...}` 注册。

### [R4-Issue 12] [`R4 Shell & Systemd` / `R4 Control API & Packaging`] - Severity: Nit
*   **Affected Scope:** `ssh_deployer.py:174, 187`; `inferbench-agent.service.tmpl:5, 27-28`; [Lines 115-117, 154](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L115-L154)
*   **Discrepancy Description:** (1) `ssh_deployer.py:174, 187` 仍允许 `"unknown"` 架构且缺包提示为 `inferbench-installer-{arch}-*.tar.gz`，应收敛为精确架构匹配并提示 `inferbench-agent-{arch}-*.tar.gz`；(2) 注明在 CentOS 7 / RHEL 7（systemd 219）上，既有 unit 模板的 `StartLimitIntervalSec`/`TasksMax`/`MemoryMax` 会打印无害告警并被忽略，不阻断服务启动与 OTA。
*   **Rationale:** 避免缺包误导提示并明确旧版 systemd 预期行为。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 两句补充即可完整闭环。
*   **Proposed Edit:**
    *   Location: 3.3 节 & 4.2.1 节
    *   Change: 补入 `resolve_agent_package()` 精确架构匹配与错误提示修正，以及 systemd 219 既有 unit 指令告警说明。
