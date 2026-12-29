# Goldfish Annotated Review Report (Round 2)

**Status:** resolved
**Target:** `docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md` (`full file`)
**Review Round:** Round 2 (4-Persona Adversarial Convergence Check: R2 Zoom Out, R2 Comprehension, R2 Design Critic, R2 Impl Readiness)
**Hard Scope Constraint:** 仅支持自 `v1.6.0` 起无缝升级，其他旧版本（`<= v1.5.x`）无需考虑。

## Summary

- **Total Consolidated Findings:** 16（去重归并自 4 位 Round 2 独立审查员）
  - **Blocker:** 4（均判定 `PROPOSE FIX`）
  - **Major:** 9（均判定 `PROPOSE FIX`）
  - **Nit:** 3（均判定 `PROPOSE FIX`，均为低成本高收益代码/契约对齐项）
- **ESCALATE:** 0 | **CONTEST:** 0 | **DECLINE:** 0

## Prioritized Findings & AI Suggestions

### [R2-Issue 1] [`R2 Zoom Out`] - Severity: Blocker
*   **Affected Scope:** [Lines 48, 54-56](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L48-L56) (3.1 统一入口 All-in-One 原子升级)
*   **Discrepancy Description:** All-in-One 主机（`--mode all`）控制面与本机 Agent 共享 `${INSTALL_ROOT}/current`。当前文档声明 `install-inferbench.sh` 原子升级双服务，但未定义跨脚本回滚协调：若 `install-control.sh` 已成功切换 `current` 并完成 SQLite 迁移启动控制面，随后 `bootstrap-agent.sh` 失败并执行自身 `rollback()`，它会把共享 `current` 切回 `$PREV_TARGET` 并 `rm -rf "$REL_DIR"`，直接删掉正在运行的控制面目录且不回滚 SQLite，造成脑裂。
*   **Rationale:** 会直接破坏 `v1.6.0+` All-in-One 存量升级的原子性承诺。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 真实存在的高危跨脚本回滚缺口。
*   **Proposed Edit:**
    *   Location: 3.1 节 & 3.2 节
    *   Change: 明确 All-in-One 协调事务：`install-inferbench.sh` 在 `all` 模式下向 `bootstrap-agent.sh` 传递 `--co-located-with-control`（复用已切换的 `current`，禁止其独立修改 `current` 或 `rm -rf "$REL_DIR"`）；若本机 Agent 健康检查失败，由 `install-inferbench.sh` 统一编排全量回滚（停 Agent → 停控制面 → 恢复控制面 SQLite/`users.json` 备份 → 切回旧 `current` → 双服务 `systemctl reset-failed` → 重启旧控制面与旧 Agent）。

### [R2-Issue 2] [`R2 Zoom Out` / `R2 Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 37, 68](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L37-L68) (2.2 G3 & 3.1 Agent 配置全量继承)
*   **Discrepancy Description:** Round 1 修改中要求“移除 `bootstrap-agent.sh` Line 27/605 的 `SCHEME="http"` 硬编码以保留 `INFERBENCH_CONTROL_URL` 的 `http`/`https`”。但源码 `bootstrap-agent.sh:605` 的 `${SCHEME}` 仅用于探测**本机 Node Agent**（`HEALTH_ENDPOINT="${SCHEME}://127.0.0.1:${AGENT_PORT}/v1/health"`），而 `inferbench-agent.service.tmpl:22` 启动的本机 Agent 始终监听明文 HTTP。
*   **Rationale:** 若控制面位于 HTTPS 反代后而将 `SCHEME` 推导为 `https`，每次 Agent 升级与批量 OTA 都会向本机发 `https://127.0.0.1:<port>/v1/health`，100% TLS 握手失败并触发误回滚。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** Round 1 引入的真实代码级误改，必须立刻解耦纠正。
*   **Proposed Edit:**
    *   Location: 2.2 G3 与 3.1 节第 3 点
    *   Change: 明确解耦：本机健康探测固定使用明文 `LOCAL_HEALTH_SCHEME="http"`（`http://127.0.0.1:${AGENT_PORT}/v1/health`），仅对远端回调地址 `INFERBENCH_CONTROL_URL` 完整保留 `agent.env` / CLI 中的 `http://` 或 `https://` scheme 与路径。

### [R2-Issue 3] [`R2 Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 95-97, 335](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L95-L97) (3.2 步骤 3 & Phase 1)
*   **Discrepancy Description:** 设计将 `BACKUP_DIR` 迁出 `/tmp` 至持久化路径 `${STATE_DIR}/backups/pre-upgrade-${OLD_VERSION}-${TS}/` 并按 `KEEP_RELEASES` 轮转，但源码 `install-control.sh:426-430` 的 `EXIT` trap（`cleanup_control_install()`）会无条件 `rm -rf "$BACKUP_DIR"`。设计文档未指明移除该行。
*   **Rationale:** 若不移除 `EXIT` trap 中的 `rm -rf "$BACKUP_DIR"`，升级退出瞬间持久化备份会被直接删光。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 源码精确核实，直接补入 3.2 节与 Phase 1。
*   **Proposed Edit:**
    *   Location: 3.2 节步骤 3 & Phase 1
    *   Change: 明确要求从 `install-control.sh` 的 `cleanup_control_install()` `EXIT` trap 中移除 `rm -rf "$BACKUP_DIR"`（仅清理 `$STAGE_DIR`），仅在步骤 5 健康检查通过后按 `KEEP_RELEASES` 轮转清理旧备份目录。

### [R2-Issue 4] [`R2 Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 179-182, 205](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L179-L205) (4.2.2 并发锁 & 4.2.3 租约保护)
*   **Discrepancy Description:** `POST /v1/self-upgrade` 仅在接收请求时检查一次 `active_leases()` 与 `running_jobs`，返回 `202` 后进入最长 `600s` 的异步下载窗口。但在默认 `busy_policy=skip` 下控制面不会设置 `draining_rollout_id`，且 `agent_api/app.py:605-620`（`acquire_lease`）与 `628-737`（`start_local_bench`）未检查升级中状态，存在 TOCTOU 竞态：下载期间新接入的压测会在 `bootstrap-agent.sh` 重启 Agent 时被强杀。
*   **Rationale:** 直接违背“绝不强杀在途压测”的核心租约红线。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 典型 TOCTOU 竞态，必须在 Agent 端加升级中准入护栏。
*   **Proposed Edit:**
    *   Location: 4.2.2 节 & 4.2.3 节 & Phase 2
    *   Change: 明确 `POST /v1/self-upgrade` 受理并持锁后立即置位进程内 `_upgrade_in_progress` 标志；`NodeAgentService.acquire_lease()` 与 `start_local_bench()` 检查 `_upgrade_in_progress` 或 `.upgrade.lock`，若升级进行中直接拒绝并返回 `409 UPGRADE_IN_PROGRESS`；同时在拉起 `run-upgrade.sh` 前二次复核 `active_leases()` 与 `running_jobs` 为空。

### [R2-Issue 5] [`R2 Zoom Out`] - Severity: Major
*   **Affected Scope:** [Lines 61, 113-115](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L61-L115) (3.1 & 3.3 种子库校验与轮转)
*   **Discrepancy Description:** `install-control.sh` 在门禁与健康检查通过前即执行 `seed_full_platform_agent_bank()`，若新控制面失败回滚，`$AGENT_KITS_DIR` 已被新包污染或旋转删旧；且当前按日期命名（`inferbench-agent-${arch}-YYYYMMDD.tar.gz`）在同日热修发布（如 `v1.6.0` 与 `v1.6.1`）时会直接原地覆盖旧版本包。
*   **Rationale:** 控制面回滚后会导致种子库与控制面版本失配。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 将种子库写入与轮转延后至健康检查通过之后，并解决同日覆盖问题。
*   **Proposed Edit:**
    *   Location: 3.2 节步骤 5 & 3.3 节
    *   Change: 明确 `$AGENT_KITS_DIR` 的新包写入与旧包轮转（每架构保留最新 2 个版本）**延后至步骤 5 新控制面健康检查通过后执行**；种子库归档命名引入版本号（`inferbench-agent-${arch}-${VERSION}-${DATE}.tar.gz`）或在落盘时按版本号区分文件名，避免同日热修原地覆盖。

### [R2-Issue 6] [`R2 Zoom Out`] - Severity: Major
*   **Affected Scope:** [Lines 159, 182](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L159-L182) (4.2.1 脱离升级器 & 4.2.2 并发锁)
*   **Discrepancy Description:** `POST /v1/self-upgrade` 由旧 Agent 进程持有 `.upgrade.lock`（`fcntl.flock`），但 `bootstrap-agent.sh` 重启旧 Agent 进程时内核会自动释放该文件锁；此时 `run-upgrade.sh` 可能仍在执行善后清理或写入 `state.json`，新启动的 Agent 若收到第二个不同 `upgrade_id` 请求会产生碰撞。
*   **Rationale:** 文件锁生命周期未覆盖脱离升级器全过程。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 将锁持有权延伸至 `run-upgrade.sh` 全生命周期即可彻底闭合窗口。
*   **Proposed Edit:**
    *   Location: 4.2.1 节 & 4.2.2 节
    *   Change: 明确由 `run-upgrade.sh` 在入口处获取并全程持有 `${WORK_DIR}/upgrades/.upgrade.lock` 直至 `bootstrap-agent.sh` 退出、终态写入 `state.json` 且临时包清理完成；Agent 端接收新请求前同时校验 `.upgrade.lock` 未被占用且 `state.json` 不处于活跃非终态。

### [R2-Issue 7] [`R2 Zoom Out` / `R2 Design Critic`] - Severity: Major
*   **Affected Scope:** [Lines 88-93](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L88-L93) (3.2 步骤 1 在途门禁)
*   **Discrepancy Description:** 步骤 1 使用 `${CONTROL_PORT}` 与 `X-Cluster-Token` 探测旧控制面 `/v1/system/upgrade-readiness`。若管理员升级时显式传入 `--port <NEW_PORT>` 或 `--token <NEW_TOKEN>`，探针会连错端口或发错 Token，导致误判停服或 401 fail-closed。
*   **Rationale:** 显式变更端口或轮换 Token 是合理运维场景，门禁探针必须针对正在运行的旧实例。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 在应用 CLI 覆盖前先记录 `OLD_CONTROL_PORT` 与 `OLD_CLUSTER_TOKEN` 专供门禁探针使用。
*   **Proposed Edit:**
    *   Location: 3.2 节步骤 1
    *   Change: 明确在应用 CLI 覆盖参数前，从既有 `control.env` 提取 `OLD_CONTROL_PORT` 与 `OLD_CLUSTER_TOKEN`，步骤 1 门禁固定探测 `http://127.0.0.1:${OLD_CONTROL_PORT}/v1/system/upgrade-readiness` 并携带 `OLD_CLUSTER_TOKEN`。

### [R2-Issue 8] [`R2 Design Critic`] - Severity: Major
*   **Affected Scope:** [Lines 153-159](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L153-L159) (4.2.1 脱离式升级器)
*   **Discrepancy Description:** `run-upgrade.sh` 调用 `bootstrap-agent.sh --kit-tar <pkg> --upgrade --expected-version <ver>` 时未传递 `--install-root`、`--work-dir`、`--env-dir`、`--service-manager`（及非 root 时的 `--allow-non-root`）。对于自定义目录或非 root `process` 模式安装的 Agent，`bootstrap-agent.sh` 会回退到默认 `/opt/inferbench` 与 `/etc/inferbench` 而找不到既有 `agent.env`。
*   **Rationale:** 会导致自定义路径或非 root 部署的节点 OTA 必然失败。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 源码 `bootstrap-agent.sh:16-18, 128-141` 确有默认路径回退，必须显式透传当前实例路径。
*   **Proposed Edit:**
    *   Location: 4.2.1 节 & 4.3.2 节
    *   Change: 明确 `NodeAgentService` 生成 `run-upgrade.sh` 时，显式透传当前实例的 `--install-root`、`--work-dir`、`--env-dir`、`--service-manager`（以及非 root 时的 `--allow-non-root`）给 `bootstrap-agent.sh`；`NodeAgentService.__init__` 同步注入 `env_dir`。

### [R2-Issue 9] [`R2 Comprehension` / `R2 Impl Readiness`] - Severity: Major
*   **Affected Scope:** [Lines 171, 178, 248, 269-286, 294, 344](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L248-L294) (4.3.3 Schema & Phase 2)
*   **Discrepancy Description:**
    1. `upgrade_node_tasks` 表仅有 `task_id`，缺少 `upgrade_id` 列（也未约定 `task_id` 即 `upgrade_id` 且满足 `^upg_[a-z0-9]{12,32}$`），导致重启恢复 `downloading` 态时无法关联 Agent 的 `upgrade_id`；
    2. Phase 2 未在 `inferbench/domain/models.py` 的 `Node` dataclass 中新增 `draining_rollout_id: str = ""`，且 `sqlite_repo.py:104-116` 的 `upsert_node()` 是全列覆盖 `ON CONFLICT(node_id) DO UPDATE SET ...`——若直接纳入 `upsert_node()`，Agent 周期性心跳携带默认值 `""` 会静默清空正在排空的 `draining_rollout_id`！
*   **Rationale:** 心跳覆盖 `draining_rollout_id` 会直接击穿 `drain_wait` 排空保护。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 两项均为非常关键的源码接线缺陷，必须显式修复。
*   **Proposed Edit:**
    *   Location: 4.3.3 节 & Phase 2
    *   Change:
        1. `upgrade_node_tasks` 明确 `task_id` 格式即 `^upg_[a-z0-9]{12,32}$` 并作为发往 Agent 的 `upgrade_id`（同时在表中补充注释说明 `task_id == upgrade_id`）；
        2. Phase 2 明确在 `domain/models.py` 的 `Node` dataclass 新增 `draining_rollout_id: str = ""`；`_row_to_node()` 读取该列，`upsert_node()` 在 `ON CONFLICT` 子句中**严禁覆盖 `draining_rollout_id`**，改由独立方法 `set_node_draining_rollout(node_id, rollout_id)` 原子更新。

### [R2-Issue 10] [`R2 Comprehension`] - Severity: Major
*   **Affected Scope:** [Lines 140, 159, 191-193, 235-244, 294](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L191-L244) (4.2.2 & 4.3.2)
*   **Discrepancy Description:**
    1. `POST /v1/self-upgrade` 同步预检后即返回 `202 Accepted` 并异步下载（最长 600s），因此下载后的 SHA-256 / `kit_manifest.json` 校验失败**不可能**再作为 HTTP `422 PACKAGE_INTEGRITY_FAILED` 返回；
    2. `<work_dir>/upgrades/state.json`、`GET /v1/self-upgrade/status`（含从未升级过时的空态响应）及心跳 `last_upgrade` 的 JSON 字段与状态枚举未正式定义。
*   **Rationale:** 同步 HTTP 错误码与异步任务失败码混淆会导致接口实现分歧。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 明确区分同步预检 HTTP 错误与异步 `state.json` 错误码，并给出紧凑 JSON 契约。
*   **Proposed Edit:**
    *   Location: 4.2.2 节 & 4.3.2 节
    *   Change:
        1. 将错误码拆分为两类：**同步预检 HTTP 错误**（`403 UPGRADE_PRIVILEGE_DENIED`、`409 AGENT_BUSY`、`409 UPGRADE_IN_PROGRESS`、`409 CO_LOCATED_CONTROL_HOST`、`422 INVALID_IDENTIFIER`、`422 DOWNGRADE_NOT_ALLOWED`、`507 INSUFFICIENT_DISK_SPACE`）与**异步执行失败码**（落盘至 `state.json.error_code`：`PACKAGE_INTEGRITY_FAILED`、`DOWNLOAD_FAILED`、`INSTALL_FAILED`）；
        2. 定义 `state.json` / `GET /v1/self-upgrade/status` 标准结构：`{upgrade_id, from_version, target_version, status, error_code, rolled_back, started_at, finished_at, output_tail}`，其中 `status` ∈ `{idle, downloading, installing, succeeded, rolled_back, failed}`；从未升级过时 `GET /v1/self-upgrade/status` 返回 `200 {"status": "idle"}`；心跳 `last_upgrade` 携带同构摘要（省略 `output_tail`）。

### [R2-Issue 11] [`R2 Comprehension`] - Severity: Major
*   **Affected Scope:** [Lines 115, 226, 251-267](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L226-L267) (4.3.1 & 4.3.3)
*   **Discrepancy Description:** `POST /v1/nodes/upgrade-rollouts` 支持 `allow_downgrade`，种子库也保留最近 2 个版本，但请求体未提供可选的 `target_version` 选择参数，且 `upgrade_rollouts` 表未持久化 `allow_downgrade` 列（控制面重启或 `retry-failed` 后会丢失该开关）。
*   **Rationale:** 缺少目标版本选择与持久化会使受控回退能力不可用。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 补齐 1 个可选入参和 1 个表字段即可闭环。
*   **Proposed Edit:**
    *   Location: 4.3.1 节 & 4.3.3 节
    *   Change: `POST /v1/nodes/upgrade-rollouts` 新增可选参数 `target_version`（默认当前控制面 `__version__`）；`upgrade_rollouts` DDL 新增 `allow_downgrade INTEGER NOT NULL DEFAULT 0`。

### [R2-Issue 12] [`R2 Design Critic`] - Severity: Major
*   **Affected Scope:** [Line 233](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L233) (4.3.2 强鉴权)
*   **Discrepancy Description:** 源码 `agent_api/app.py:827-830` 的 `_auth` 依赖默认 `x_protocol_version: str = Header(default=PROTOCOL_VERSION)`。若 `/v1/self-upgrade*` 直接复用 `Depends(_auth)`，缺失请求头时不会拒绝而是静默回退默认值。
*   **Rationale:** 与文档“强制校验显式携带、不回退默认值”的约束矛盾。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 明确新增专用依赖 `_auth_strict_protocol`。
*   **Proposed Edit:**
    *   Location: 4.3.2 节 & Phase 2
    *   Change: 明确在 `agent_api/app.py` 新增独立依赖 `_auth_strict_protocol`（`x_protocol_version: str = Header(...)` 无默认值），专供 `/v1/self-upgrade*` 路由挂载。

### [R2-Issue 13] [`R2 Impl Readiness`] - Severity: Major
*   **Affected Scope:** [Lines 330-360](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L330-L360) (第 5 章 Phase 1 / 2 / 3)
*   **Discrepancy Description:** 第 5 章各 Phase 与 `AGENTS.md` §4 强制同步矩阵仍有 3 处遗漏：
    1. Phase 1 修改 `deploy/*.sh` 与 `offline_kit_builder.py`，但遗漏同步 `.agents/skills/inferbench-init/`、`inferbench/EGM.md`、`.agents/skills/inferbench-qa/` 及打包回归测试 `test_artifact_profiles.py`、`test_artifact_payload_policy.py`、`test_full_platform_agent_bank.py`；
    2. Phase 2 新增跨层模块 `application/agent_upgrade.py`，遗漏同步 `docs/architecture.md`；
    3. Phase 2 新增 Control API 路由却把 CLI/Skills 契约同步推迟到 Phase 3，未声明两阶段合入策略或将 API/CLI 契约同步一并收口。
*   **Rationale:** 违反 `AGENTS.md` 变更同步门禁会导致 PR 门禁失败或主干漂移。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 逐条对齐 `AGENTS.md` §4 同步矩阵即可完全合规。
*   **Proposed Edit:**
    *   Location: 第 5 章 Phase 1 / 2 / 3
    *   Change: Phase 1 补齐 `.agents/skills/inferbench-init/`、`inferbench/EGM.md`、`.agents/skills/inferbench-qa/` 同步及 3 个打包回归测试；Phase 2 补齐 `docs/architecture.md` 同步，并明确 Phase 2 的 Control API 升级路由与 Phase 3 的 CLI/Skills 契约同步在同一特性分支或紧邻发布前一起收口（Phase 2 单测门禁显式验证不破坏既有 `test_agent_skills_sync.py`）。

### [R2-Issue 14] [`R2 Design Critic`] - Severity: Nit
*   **Affected Scope:** [Lines 179, 192](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L179-L192) (4.2.2 流式下载安全与断点续传)
*   **Discrepancy Description:** Agent 流式下载未声明禁用重定向（`follow_redirects=False`，防 302 泄露 `X-Cluster-Token` 或 SSRF），且未说明 `Range` 续传遇到 `200 OK` 截断重下 / `206 Partial Content` 完成后对完整落盘文件统一校验 SHA-256。
*   **Rationale:** 补齐两句即可消除重定向泄密与续传哈希误报风险。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 极低成本消除安全与可靠性边界隐患。
*   **Proposed Edit:**
    *   Location: 4.2.2 节第 1 点
    *   Change: 补充要求 Agent 下载客户端强制 `follow_redirects=False`；遇 `200 OK` 截断覆写本地暂存文件，遇 `206 Partial Content` 追加写入并在下载完成后对完整文件计算 SHA-256 校验。

### [R2-Issue 15] [`R2 Comprehension`] - Severity: Nit
*   **Affected Scope:** [Lines 127, 179, 196-201, 211-215, 224-229](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L196-L229) (4.2.3 & 4.3.1)
*   **Discrepancy Description:** 5 处轻微契约细节待显式写明：(1) 下载端点与 `/v1/self-upgrade*` 均统一携带 `X-Cluster-Token` + `X-Protocol-Version`；(2) `bootstrap-agent.sh --expected-version` 可选，未传时默认取包内 `kit_manifest.json` 的 `inferbench_version`；(3) `POST /v1/nodes/upgrade-rollouts` 新建成功返回 `202 Accepted`；(4) `retry-failed` 仅允许在 `paused` / `partial_failed` / `completed`（含 `skipped` 时）执行，非法状态转移返回 `409 INVALID_ROLLOUT_STATE`；(5) `agent_version > control_version` 归类为 `ahead`（默认不勾选，仅允许显式 `allow_downgrade=true` 选中）。
*   **Rationale:** 消除实现者猜测空间。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 5 句即可让全部接口与状态机 100% 无歧义。
*   **Proposed Edit:**
    *   Location: 3.1 节、4.2.2 节、4.2.3 节、4.3.1 节
    *   Change: 逐条补入上述 5 处显式契约说明。

### [R2-Issue 16] [`R2 Impl Readiness`] - Severity: Nit
*   **Affected Scope:** [Lines 106-109, 232, 358](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L106-L109) (3.3 / 4.3.2 / Phase 3)
*   **Discrepancy Description:** (1) `offline_kit_builder.py:684, 802` 的 `render_role_quickstart()` 硬编码了 `001–004` 迁移范围，需同步更新；(2) `NodeAgentService.__init__` 源码中工作目录属性名为 `self._work_root`（而非 `work_dir`）；(3) `AGENTS.md:24` 记录了 `tool_contract.json` 工具总数，Phase 3 新增工具后需同步更新 `AGENTS.md`。
*   **Rationale:** 精确对齐源码符号与发布文档，避免零星漂移。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 直接补入 Phase 1/2/3 清单。
*   **Proposed Edit:**
    *   Location: 4.3.2 节 & 第 5 章 Phase 1/2/3
    *   Change: Phase 1/2 注明同步更新 `render_role_quickstart()` 迁移范围文案；4.3.2 注明 Agent 工作目录对应源码 `self._work_root`；Phase 3 同步清单加入 `AGENTS.md` 工具数更新。
