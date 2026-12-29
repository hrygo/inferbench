# EGM Goldfish Review Report — Round 6 (Final Convergence Audit)

- **Target Document**: `docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md`
- **Review Scope**: Strictly `v1.6.0+` seamless in-place upgrade & pure native OTA batch update
- **Reviewers (4 Isolated Goldfish Subagents)**:
  1. **Control Service, Health & Web UI Deep Auditor** (`control_api_service.py`, `control_api_app.py`, `web_ui_index.html`, `cli_main.py`, `routes_nodes.py`) — 2 findings (`2 Major`; **`ControlPlaneService.health()` / `cluster_token` / in-flight tracking verified converged**)
  2. **Zero-Context Formal Convergence Auditor** (design doc only, zero code context) — 3 findings (`2 Major`, `1 Nit`)
  3. **Packaging, Versioned Filenames & Test Suite Auditor** (`test_artifact_profiles.py`, `offline_kit_builder.py`, `ssh_deployer.py`, `install-control.sh`, `AGENTS.md`) — **`ZERO FINDINGS — CONVERGED`**
  4. **Agent, CLI & SQLite Convergence Auditor** (`agent_api_app.py`, `registrar.py`, `lease_watchdog.py`, `cli_main.py`, `domain_models.py`, `sqlite_repo.py`) — 1 finding (`1 Major`; **`ErrorLayer.NODE_AGENT`, lock hierarchy, sync `state.json`, `sqlite_repo.py` verified converged**)
- **Deduplicated Summary**: **6 Findings** (`0 Blocker`, `5 Major`, `1 Nit`) -> **`6 PROPOSE FIX`**, `0 CONTEST`, `0 ESCALATE`, `0 DECLINE`
- **Status**: `resolved` (user accepted `ac all`; all 6 fixes applied to design doc)

---

## Deduplicated Findings & Resolution Proposals

### [R6-F1] `Major` — `web_ui/index.html` 静态资源已带硬编码 `?v=20261222rXX`，直接追加 `?v=<__version__>` 会生成非法双问号 URL
- **Source**: R6 Control Service & Web UI Auditor
- **Affected Scope**: 设计文档 G6, §4.4, Phase 3
- **Discrepancy**: 实查 `inferbench/interfaces/web_ui/index.html`（Lines 10, 12–13, 2287–2298），全部本地静态资源已带硬编码 `?v=`（如 `./app-core.js?v=20261222r34`）。若按文档“自动附加 `?v=<__version__>`”实现，将生成 `./app-core.js?v=20261222r34?v=1.6.1`。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 修正 G6、§4.4 与 Phase 3 表述：明确 `GET /` 与 `GET /index.html` 对本地静态 JS/CSS/SVG 引用执行**替换已有 `v=...` 参数**（无 `?v=` 时才追加 `?v=<__version__>`）。

---

### [R6-F2] `Major` — 显式 `GET /` 与 `GET /index.html` 路由绕过 `_RevalidatingStaticFiles`，必须自行设置 `Cache-Control: no-cache`
- **Source**: R6 Control Service & Web UI Auditor
- **Affected Scope**: 设计文档 §4.4, Phase 3
- **Discrepancy**: 设计文档称新增 `GET /` 与 `GET /index.html` 路由可“保留既有 `_RevalidatingStaticFiles` 的 `Cache-Control: no-cache`”。实查 `control_api/app.py:126-132`，显式路由注册在 `app.mount("/")` 之前，请求不会经过 `_RevalidatingStaticFiles.get_response()`。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.4 与 Phase 3 中明确要求 `GET /` 与 `GET /index.html` 响应本身显式设置 `Cache-Control: no-cache` 头，确保升级后浏览器重新拉取改写后的 `index.html`。

---

### [R6-F3] `Major` — `install-control.sh` 缺少 `BACKUP_COMPLETE` / `CURRENT_SWITCHED` 分阶段回滚守卫
- **Source**: R6 Zero-Context Formal Convergence Auditor
- **Affected Scope**: 设计文档 §3.2 (Step 2–5), Phase 1
- **Discrepancy**: Step 2 在备份与切换前即置位 `ROLLBACK_ARMED=1`，而 Step 5 回滚流程无条件执行“校验备份完整性 → 恢复快照 → 切回旧 `current` → 重启旧服”。若在 Step 2 或 Step 3 中途退出，备份尚不完整会导致回滚中止（服务停机）或覆盖完好线上文件。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §3.2 与 Phase 1 中明确引入分阶段守卫 `BACKUP_COMPLETE=0|1` 与 `CURRENT_SWITCHED=0|1`：仅当 `BACKUP_COMPLETE=1` 且已进入切换/写配置阶段时才恢复快照，仅当 `CURRENT_SWITCHED=1` 时才切回旧 `current`；若在 Step 2/3 中途失败，直接跳过快照恢复并执行 `systemctl reset-failed` 重启原控制面。

---

### [R6-F4] `Major` — `POST /v1/self-upgrade` 未显式规定“同 `upgrade_id` 幂等短路”优先于 `.upgrade.lock` 检查
- **Source**: R6 Zero-Context Formal Convergence Auditor
- **Affected Scope**: 设计文档 §4.2.2
- **Discrepancy**: 若网络超时重试同一 `upgrade_id` 时脱离升级器已持有 `.upgrade.lock`，先校验 `.upgrade.lock` 会误返 `409 UPGRADE_IN_PROGRESS` 而非幂等 `202`。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.2.2 中明确 `self._upgrade_lock` 临界区内的检查顺序：**第一步**先比对 `state.json.upgrade_id == req.upgrade_id`（命中即刻幂等返回 `202` 与当前状态，无论活跃态还是终态）；未命中再校验 `.upgrade.lock`、活跃态与租约空闲。

---

### [R6-F5] `Major` — CLI 传参启动 Agent 时 `registrar.py` 仅读 `os.environ` 会漏报 `service_manager` / `install_root` / `is_control_host`
- **Source**: R6 Agent, CLI & SQLite Convergence Auditor
- **Affected Scope**: 设计文档 §4.3.2, Phase 2
- **Discrepancy**: `cli/main.py` 将新增字段注入 `NodeAgentService`，但 `registrar.py:143-148` 仅从 `os.environ` 读取 `INFERBENCH_IS_CONTROL_HOST` 并依赖 `self._capabilities_fn()`。若仅通过 CLI 参数（未设环境变量）启动，`build_register_payload()` 会漏报 `is_control_host` 等字段。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.3.2 与 Phase 2 中明确由 `NodeAgentService.capabilities()` 统一输出 `service_manager`、`install_root`、`is_control_host`（`registrar.py` 的 `build_register_payload()` 优先消费 `capabilities()` 结果），保证 CLI 参数与环境变量双路径单一事实源。

---

### [R6-F6] `Nit` — All-in-One 模式下 `bootstrap-agent.sh --co-located-with-control` 需显式禁用自身独立 `ROLLBACK_ARMED` 回滚
- **Source**: R6 Zero-Context Formal Convergence Auditor
- **Affected Scope**: 设计文档 §3.1, §3.2, Phase 1
- **Discrepancy**: `--co-located-with-control` 未明确声明禁用 `bootstrap-agent.sh` 自身的 `ROLLBACK_ARMED` 回滚分支，可能与 `install-control.sh --rollback-handoff` 发生双回滚竞争。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 明确 `--co-located-with-control` 模式下 `bootstrap-agent.sh` 禁用自身 `ROLLBACK_ARMED` 回滚（仅清理临时解压目录并返回非零退出码），由 `install-inferbench.sh` 统一调用 `install-control.sh --rollback-handoff` 执行协同原子回滚。

---

## Verified Converged Areas (Round 6)
- **0 Blocker**：全部 4 位审查员均未发现任何 `Blocker`。
- **打包规范与测试套件（`test_artifact_profiles.py` / `offline_kit_builder.py` / `ssh_deployer.py` / `install-control.sh` / `AGENTS.md`）**：`ZERO FINDINGS — CONVERGED`。
- **`ControlPlaneService.health()`、`cluster_token`、`upgrade-readiness` 在途追踪、`ErrorLayer.NODE_AGENT`、Agent 锁序与 `sqlite_repo.py`**：全部逐行实码核验收敛。
