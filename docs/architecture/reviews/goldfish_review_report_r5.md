# EGM Goldfish Review Report — Round 5 (Final Convergence Audit)

- **Target Document**: `docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md`
- **Review Scope**: Strictly `v1.6.0+` seamless in-place upgrade & pure native OTA batch update
- **Reviewers (4 Isolated Goldfish Subagents)**:
  1. **Control Plane Wiring, Health & CLI Entrypoint Deep Auditor** (`control_api_app.py`, `cli_main.py`, `routes_nodes.py`, `AGENTS.md`, `cmd_api.py`) — 5 findings (2 Blocker, 2 Major, 1 Nit)
  2. **Zero-Context Formal Convergence Auditor** (design doc only, zero code context) — 2 findings (2 Major)
  3. **Agent Watchdog, Lock Hierarchy & Registrar Deep Auditor** (`lease_watchdog.py`, `agent_api_app.py`, `registrar.py`, `cli_main.py`, `domain_models.py`) — 3 findings (3 Major; **Lock hierarchy `_upgrade_lock -> _watchdog -> _jobs_lock` verified deadlock-free**)
  4. **Shell Scripts, Packaging & Rollback Convergence Auditor** (`install-inferbench.sh`, `install-control.sh`, `bootstrap-agent.sh`, `inferbench-service.sh`, `inferbench-agent.service.tmpl`, `offline_kit_builder.py`, `ssh_deployer.py`) — **`ZERO FINDINGS — CONVERGED`**
- **Deduplicated Summary**: **9 Findings** (`2 Blocker`, `6 Major`, `1 Nit`) -> **`9 PROPOSE FIX`**, `0 CONTEST`, `0 ESCALATE`, `0 DECLINE`
- **Status**: `resolved` (user accepted `acc all`; all 9 fixes applied to design doc)

---

## Deduplicated Findings & Resolution Proposals

### [R5-F1] `Blocker` — `control_api_app.py` 缺失 `cluster_token_dependency` 定义且未列入 Phase 1 文件清单
- **Source**: R5 Control & CLI Auditor
- **Affected Scope**: 设计文档 §3.2, §4.3.1, Phase 1, Phase 2
- **Discrepancy**: 设计文档在 `GET /v1/system/upgrade-readiness` 与 `build_agent_package_download_router(service, *, cluster_token_dependency)` 中均引用 `cluster_token_dependency`。但实查 `inferbench/interfaces/control_api/app.py:59-100`，仅存在 `_verify_token`（接受普通个人 Token，不校验 `X-Protocol-Version`）与 `_require_admin`，并不存在 `cluster_token_dependency`，且 `app.py` 未列入 Phase 1 修改清单。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 在 §3.2、§4.3.1 及 Phase 1/2 清单中明确修改 `inferbench/interfaces/control_api/app.py`：新增专用 `_verify_cluster_token`（常量时间比对原始集群 Token，拒绝个人 Token）暴露为 `cluster_token_dependency`，并在 Agent 下载端点同步强制校验 `X-Protocol-Version`。

---

### [R5-F2] `Blocker` — `inferbench/interfaces/cli/main.py` 缺失于全部阶段（Agent 新增环境/CLI 绑定与 Control 重启收敛未接线）
- **Source**: R5 Control & CLI Auditor + R5 Watchdog & Lock Auditor
- **Affected Scope**: 设计文档 §4.3.2, §4.3.3, Phase 2
- **Discrepancy**:
  1. `cli/main.py:138-150`（`_cmd_serve_agent`）构造 `NodeAgentService(...)` 时未传递 `control_url`、`install_root`、`env_dir`、`service_manager`、`is_control_host`；`cli/main.py:462-495`（`build_parser()`）未定义对应 CLI 参数与环境变量默认值。
  2. `cli/main.py:95-102`（`_cmd_serve_control`）是控制面重启时调用 `svc.reconcile_orphaned_jobs()` 与 `svc.reconcile_orphaned_exports()` 的实际入口。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 将 `inferbench/interfaces/cli/main.py` 显式纳入 §4.3.2、§4.3.3 与 Phase 2 清单：补齐 4 个 Agent 参数/环境变量绑定与注入，并在 `_cmd_serve_control()` 启动路径调用 `svc.reconcile_orphaned_upgrade_rollouts()`。

---

### [R5-F3] `Major` — `ErrorEnvelope(layer="agent", ...)` 调用在运行期会触发 `AttributeError`
- **Source**: R5 Watchdog & Lock Auditor
- **Affected Scope**: 设计文档 §4.3.2
- **Discrepancy**: `inferbench/domain/models.py:87-112` 中 `ErrorLayer` 枚举无 `"agent"` 成员，合法成员为 `ErrorLayer.NODE_AGENT`，且 `to_dict()` 直接访问 `self.layer.value`；传字符串会抛出 `AttributeError`。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 在 §4.3.2 及 Phase 2 验收门禁中更正为 `ErrorEnvelope(layer=ErrorLayer.NODE_AGENT, ...).to_dict()`。

---

### [R5-F4] `Major` — `ControlPlaneRegistrar.upgrade_status_fn` 绑定位置与实际依赖注入不符
- **Source**: R5 Watchdog & Lock Auditor
- **Affected Scope**: 设计文档 §4.3.2
- **Discrepancy**: `create_agent_fastapi_app()` 不构造 `ControlPlaneRegistrar`，实际构造与回调注入均在 `cli/main.py:153-165`。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 在 §4.3.2 及 Phase 2 中更正为在 `cli/main.py` 的 `_cmd_serve_agent()` 构造 `ControlPlaneRegistrar(...)` 时通过构造注入传入 `upgrade_status_fn=svc.get_upgrade_summary`。

---

### [R5-F5] `Major` — All-in-One 模式 `install-control.sh` Step 3 与 handoff 元数据未备份/记录 `agent.env`
- **Source**: R5 Formal Convergence Auditor
- **Affected Scope**: 设计文档 §3.1, §3.2 Step 3, Phase 1
- **Discrepancy**: `--rollback-handoff` 承诺恢复 `agent.env`，但 Step 3 备份清单与 handoff 元数据未包含 `agent.env` / `HAD_AGENT_ENV`。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 在 §3.1、§3.2 Step 3 与 Phase 1 中明确若 `${ENV_DIR}/agent.env` 存在则以 `0600` 快照至 `${BACKUP_DIR}/agent.env`，并在 handoff 记录 `HAD_AGENT_ENV=0|1` 与 `AGENT_ENV_PATH`。

---

### [R5-F6] `Major` — `POST /v1/self-upgrade` 缺少锁内同步持久化 `state.json` 要求，存在同 `upgrade_id` 重试竞态
- **Source**: R5 Formal Convergence Auditor
- **Affected Scope**: 设计文档 §4.1, §4.2.2, §4.3.2, Phase 2
- **Discrepancy**: 返回 `202` 与异步写入 `state.json` 之间存在窗口，导致同 `upgrade_id` 重试误返 `409` 或 `GET /status` 读到旧状态。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 强制要求在 `self._upgrade_lock` 临界区内、释放锁与返回 `202` 前同步原子写入初始 `state.json`（`status: "downloading"`）并更新内存态。

---

### [R5-F7] `Major` — `web_ui` 静态缓存诊断失实，且 `index.html` 动态 `?v=<__version__>` 渲染漏列 `control_api/app.py`
- **Source**: R5 Control & CLI Auditor
- **Affected Scope**: 设计文档 G6, §4.4, Phase 3
- **Discrepancy**: `_RevalidatingStaticFiles` 已设置 `Cache-Control: no-cache`，而 `StaticFiles(html=True)` 无法动态改写 `index.html` 注入 `?v=<__version__>`。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 修正 G6 诊断，并将 `inferbench/interfaces/control_api/app.py` 纳入 §4.4 与 Phase 3（在 `app.mount("/")` 前注册显式 `GET /` 与 `GET /index.html` 路由注入 `?v=<__version__>`）。

---

### [R5-F8] `Major` — `routes_health.py` 不存在，Phase 1 需明确 `upgrade-readiness` 路由落点于 `control_api/app.py`
- **Source**: R5 Control & CLI Auditor
- **Affected Scope**: 设计文档 §3.2, §4.3.1, Phase 1
- **Discrepancy**: 代码库无 `routes_health.py`，`/v1/health` 内联定义于 `control_api/app.py:102-104`。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 移除不存在的 `routes_health.py` 占位名，明确将 `GET /v1/system/upgrade-readiness` 内联注册在 `control_api/app.py`（紧邻 `/v1/health`）。

---

### [R5-F9] `Nit` — Phase 3 800 行门禁验收清单漏列受控模块 `inferbench/interfaces/cli/main.py`
- **Source**: R5 Control & CLI Auditor
- **Affected Scope**: 设计文档 §4.4, Phase 3
- **Discrepancy**: `AGENTS.md:57` 将 `main.py` 列为受控 `<= 800` LOC 模块（当前 667 行）。
- **Category**: `PROPOSE FIX`
- **Resolution**: `APPLIED` — 在 §4.4 与 Phase 3 门禁验收清单中补充 `inferbench/interfaces/cli/main.py <= 800 LOC` 检查。

---

## Verified Converged Areas (Round 5)
- **Shell 脚本、打包器与原子回滚全链路**：`ZERO FINDINGS — CONVERGED`（全部 7 个脚本/打包文件与 `AGENTS.md` 规范逐行核对通过）。
- **Agent 锁层级 (`_upgrade_lock -> _watchdog -> _jobs_lock`)**：对照 `lease_watchdog.py` 与 `agent_api/app.py` 实码核验，确认零死锁、零锁序反转。
