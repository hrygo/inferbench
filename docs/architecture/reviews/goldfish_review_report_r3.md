# Goldfish Annotated Review Report (Round 3)

**Status:** resolved
**Target:** `docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md` (`full file`)
**Review Round:** Round 3 (4-Persona Convergence Check — including full cross-check against `deploy/install-inferbench.sh`)
**Hard Scope Constraint:** 仅支持自 `v1.6.0` 起无缝升级，其他旧版本（`<= v1.5.x`）无需考虑。

## Summary

- **Total Consolidated Findings:** 8（去重归并自 4 位 Round 3 独立审查员；`R3 Impl Readiness` 已收敛至 `0 Blocker / 0 Major / 1 Nit`）
  - **Blocker:** 3（均源于本轮首次纳入真实 `deploy/install-inferbench.sh` 源码交叉核对，全部判定 `PROPOSE FIX`）
  - **Major:** 4（全部判定 `PROPOSE FIX`）
  - **Nit:** 1（合并 2 处细节对齐，判定 `PROPOSE FIX`）
- **ESCALATE:** 0 | **CONTEST:** 0 | **DECLINE:** 0

## Prioritized Findings & AI Suggestions

### [R3-Issue 1] [`R3 Zoom Out`] - Severity: Blocker
*   **Affected Scope:** [Lines 54-57, 72-74, 351](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L54-L57) (3.1 统一入口参数继承 & Phase 1)
*   **Discrepancy Description:** `deploy/install-inferbench.sh`（Lines 12-13, 29, 210-217, 381-390, 412-421）无条件将硬编码默认值 `--port 8800`、`--port 8810`、`--service-manager auto`、`--node-id $(hostname -s)`、`--advertise-host $(hostname -I)` 透传给子脚本，且在自身 `release_port_guard.py`、`capture_node_observation`、`wait_for_node` 中也直接使用这些硬编码端口。设计文档仅在 `install-inferbench.sh` 加了 `MODE_EXPLICIT`，导致零参数升级时硬编码默认值反而覆盖了子脚本的 `.env` 继承。
*   **Rationale:** 在自定义端口、`node-id`、`advertise-host` 或固定 `service-manager` 的主机上运行零参数升级命令会静默覆盖存量配置。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 真实源码行级缺陷，必须同步改造 `install-inferbench.sh` 的全参数显式标记。
*   **Proposed Edit:**
    *   Location: 3.1 节第 1 点 & Phase 1
    *   Change: 明确 `install-inferbench.sh` 为全部可透传参数引入 `*_EXPLICIT` 标记：未由 CLI 显式指定的参数**不向子脚本透传默认值**；同时在执行 `release_port_guard.py`、`capture_node_observation`、`wait_for_node` 前，从既有 `control.env` / `agent.env` 读取继承后的真实端口、URL 与 `NODE_ID`。

### [R3-Issue 2] [`R3 Zoom Out`] - Severity: Blocker
*   **Affected Scope:** [Lines 55-56, 65, 70-79](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L55-L79) (3.1 自动推导 `MODE="agent"`)
*   **Discrepancy Description:** `deploy/install-inferbench.sh:154-163` 在 `MODE="agent"` 时若未显式传入 `--control-url` 和 `--token/--token-file` 会直接以退出码 `2` 终止，且 Lines 483-500 依赖这些变量执行 `wait_for_node` 与 `show_association`。当纯 Agent 主机执行零参数 `install-inferbench.sh --kit-tar ...` 自动推导为 `agent` 模式时，会在调起 `bootstrap-agent.sh` 前直接报错退出。
*   **Rationale:** 阻断纯 Agent 节点使用统一入口零参数存量升级。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 源码精确命中，放宽存量态参数检查并回填即可。
*   **Proposed Edit:**
    *   Location: 3.1 节第 1 点 & Phase 1
    *   Change: 明确 `install-inferbench.sh` 在 `MODE="agent"` 且 `${ENV_DIR}/agent.env` 存在（存量升级态）时，放宽 Lines 154-163 的必填校验，自动从 `${ENV_DIR}/agent.env` 读取 `INFERBENCH_CONTROL_URL`、`INFERBENCH_CLUSTER_TOKEN`、`INFERBENCH_NODE_ID`、`INFERBENCH_AGENT_PORT` 供后续验收使用。

### [R3-Issue 3] [`R3 Zoom Out` / `R3 Design Critic`] - Severity: Blocker
*   **Affected Scope:** [Lines 57, 94-96, 100-101](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L57-L101) (3.1 All-in-One 协同回滚 & 3.2 步骤 5 延迟播种)
*   **Discrepancy Description:** `install-inferbench.sh` 中 `install-control.sh` 作为子进程跑完退出后才启动 `bootstrap-agent.sh`：(1) `install-control.sh` 在健康通过后即写入 `$AGENT_KITS_DIR` 并轮转旧包/旧备份，若随后的本机 Agent 失败，种子库已被污染；(2) `install-control.sh` 的 `BACKUP_DIR`、`PREV_TARGET`、`PREV_MANAGER`、`HAD_*` 与配置快照（`control.env`、`dsh-client.env`、unit 文件、`bin/*`、`run/*`）均为子进程局部变量，主脚本缺少跨进程回滚契约。
*   **Rationale:** 缺少确定性的跨脚本交接文件，All-in-One 协同原子回滚无法安全落地。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 定义简洁的 `--defer-finalize` / `--handoff-file` 契约即可彻底闭环。
*   **Proposed Edit:**
    *   Location: 3.1 节第 1 点、3.2 节步骤 5 & Phase 1
    *   Change: `install-control.sh` 新增 `--defer-finalize`、`--handoff-file <path>`、`--finalize-handoff <path>`、`--rollback-handoff <path>`：`all` 模式下 `install-inferbench.sh` 传入 `--defer-finalize --handoff-file <tmp>`，使 `install-control.sh` 暂缓种子库播种与备份/旧包轮转并将 `BACKUP_DIR`、`PREV_TARGET`、`PREV_MANAGER`、`HAD_*` 等元数据落盘至 handoff 文件；待本机 `bootstrap-agent.sh --co-located-with-control` 及 `wait_for_node` 全部通过后调用 `--finalize-handoff` 完成播种与轮转；若任一步失败则调用 `--rollback-handoff` 统一恢复 SQLite、`users.json`、`control.env`、`dsh-client.env`、unit 文件、`bin/*`、`run/*`、`current` 与 `agent.env`。

### [R3-Issue 4] [`R3 Comprehension`] - Severity: Major
*   **Affected Scope:** [Lines 184, 217, 256-258, 266-283](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L184-L283) (4.2.2 / 4.2.3 / 4.3.2 / 4.3.3)
*   **Discrepancy Description:**
    1. `cancel` 需等待在途安装收敛后再标为 `cancelled`，但 `upgrade_rollouts.status` 缺少持久化中间态 `cancelling`（重启后无法区分取消中与运行中）；
    2. 下载完成后、拉起 `run-upgrade.sh` 前的二次租约复核若发现节点变忙，未明确写入 `state.json.error_code = "AGENT_BUSY"` 及控制面的归类规则。
*   **Rationale:** 补齐两个状态枚举即可消除重启取消语义和二次租约失败归类歧义。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 两处均为清晰的状态机完备性缺口。
*   **Proposed Edit:**
    *   Location: 4.2.2 节、4.2.3 节、4.3.2 节、4.3.3 节
    *   Change: (1) `upgrade_rollouts.status` 枚举新增 `cancelling`（`cancel` 立即持久化为 `cancelling`，待所有在途任务收敛后自动转 `cancelled`，重启后同样保持取消语义不恢复派发）；(2) 异步 `state.json.error_code` 新增 `AGENT_BUSY`（二次复核失败时释放 `_upgrade_in_progress` 与锁并写 `status="failed", error_code="AGENT_BUSY"`，控制面按 `busy_policy` 与同步 `409 AGENT_BUSY` 一致处理）。

### [R3-Issue 5] [`R3 Design Critic`] - Severity: Major
*   **Affected Scope:** [Lines 133-137, 161, 183-184](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L161-L184) (4.2.1 & 4.2.2 并发锁与崩溃恢复)
*   **Discrepancy Description:**
    1. `agent_api/app.py` 现有 `self._watchdog`（Line 166）与 `self._jobs_lock`（Line 182）是两把独立锁，FastAPI 同步路由在线程池并发执行；若 `POST /v1/self-upgrade` 与 `acquire_lease()`/`start_local_bench()` 不共用同一把互斥锁，检查与置位 `_upgrade_in_progress` 之间仍存在微小竞态；
    2. 若 Agent 在 `state.json.status == "downloading"` 期间意外崩溃重启，`.upgrade.lock` 未被持有但 `state.json` 仍停留在非终态，按现有规则会永久返回 `409 UPGRADE_IN_PROGRESS` 死锁后续升级。
*   **Rationale:** 共享单锁可彻底消灭线程竞态，启动对账可杜绝崩溃卡死。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 补齐两行并发与启动对账规范即可 100% 免疫。
*   **Proposed Edit:**
    *   Location: 4.2.2 节第 2 点 & Phase 2
    *   Change: 明确在 `NodeAgentService` 中引入单一进程内互斥锁 `self._upgrade_lock`（`threading.Lock`）共同保护 `POST /v1/self-upgrade`、`acquire_lease()` 与 `start_local_bench()` 的检查与置位；且 Agent 启动初始化时若检测到 `state.json.status == "downloading"` 且 `.upgrade.lock` 未被任何存活进程持有，自动将 `state.json` 收敛为 `status="failed", error_code="AGENT_RESTARTED_DURING_DOWNLOAD"` 防止永久死锁。

### [R3-Issue 6] [`R3 Design Critic`] - Severity: Major
*   **Affected Scope:** [Lines 207, 217, 261-263, 309](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L207-L309) (4.2.3 & 4.3.3 `draining_rollout_id`)
*   **Discrepancy Description:** `set_node_draining_rollout(node_id, rollout_id)` 缺少条件 CAS SQL（存在跨 rollout 误清风险），且未明确节点在正常升级完成/失败/回滚后何时释放 `draining_rollout_id`（不释放会导致升级后的节点永久返回 `409 NodeDrainingError`）。
*   **Rationale:** 必须明确排空锁的 CAS 语义与终态必释放保证。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 改为 CAS 获取/释放对，并在全部终态统一释放。
*   **Proposed Edit:**
    *   Location: 4.2.3 节 & 4.3.3 节 & Phase 2
    *   Change: 拆分为条件 CAS 方法：`acquire_node_draining_rollout(node_id, rollout_id)`（`WHERE node_id = ? AND draining_rollout_id = ''`）与 `release_node_draining_rollout(node_id, rollout_id)`（`WHERE node_id = ? AND draining_rollout_id = ?`），并在节点任务进入任意终态（`succeeded` / `rolled_back` / `skipped` / `failed` / `cancelled`）的统一终态钩子中无条件调用释放。

### [R3-Issue 7] [`R3 Design Critic`] - Severity: Major
*   **Affected Scope:** [Line 59](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L59) (3.1 控制面配置前置读取)
*   **Discrepancy Description:** 源码 `install-control.sh:535-555` 使用 `$RUNTIME_PYTHON` 安全解析 `control.env`，而 `$RUNTIME_PYTHON` 在 Line 432 解压归档后才存在；若将读取前置到 Line 321（`AGENT_KITS_DIR` 解析前），不能使用 `$RUNTIME_PYTHON`，也不可退回不安全的 `source`。
*   **Rationale:** 避免 `set -euo pipefail` 下未绑定变量崩溃或引入 shell 注入风险。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 明确使用安全纯 Bash 行解析函数即可零依赖前置读取。
*   **Proposed Edit:**
    *   Location: 3.1 节第 2 点
    *   Change: 明确在解压归档前使用安全纯 Bash 键值解析函数（`IFS='=' read -r k v`，仅接受白名单 `INFERBENCH_*` 键并剥离首尾引号，严禁 `source` / `eval`）前置读取 `control.env`（及 `agent.env`）。

### [R3-Issue 8] [`R3 Design Critic` / `R3 Impl Readiness`] - Severity: Nit
*   **Affected Scope:** [Line 163, Lines 353-357](docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md#L163-L357) (4.2.1 瞬态单元清理 & Phase 1 门禁)
*   **Discrepancy Description:** (1) `run-upgrade.sh` 在自身退出前执行 `systemctl reset-failed "inferbench-agent-upgrade-${UPGRADE_ID}.service"` 对自身随后非零退出产生的 failed 状态无效，应在下次 Agent 预检拉起 `systemd-run` 前外部清理历史失败单元；(2) Phase 1 修改 `offline_kit_builder.py`，按 `AGENTS.md:67` 需在 Phase 1 验收门禁补齐 `tests/inferbench/test_clean_architecture_boundaries.py` 与 `tests/inferbench/test_dsh_closed_loop.py`。
*   **Rationale:** 对齐 systemd 生命周期语义与 `AGENTS.md` §4 单 PR 必跑门禁。
*   **AI Suggestion:** PROPOSE FIX
*   **Justification:** 两处极小改动即可彻底闭环。
*   **Proposed Edit:**
    *   Location: 4.2.1 节 & 第 5 章 Phase 1 验收门禁
    *   Change: (1) 将 `systemctl reset-failed "inferbench-agent-upgrade-*.service" >/dev/null 2>&1 || true` 移至 Agent 拉起 `systemd-run` 前的预检阶段；(2) 在 Phase 1 回归测试命令中补齐 `tests/inferbench/test_clean_architecture_boundaries.py` 与 `tests/inferbench/test_dsh_closed_loop.py`。
