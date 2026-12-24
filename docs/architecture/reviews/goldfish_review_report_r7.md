# EGM Goldfish Review Report — Round 7 (Post-Platform-Upgrade & Per-Node Token Audit)

- **Target Document**: `docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md`
- **Review Scope**: Strictly `v1.6.0+` seamless in-place upgrade, All-in-One 「平台升级」, & pure native OTA batch update
- **Reviewers (4 Isolated Goldfish Subagents)**:
  1. **Control Plane, Platform Upgrade & Web UI Deep Auditor** (`control_api_app.py`, `routes_nodes.py`, `control_api_service.py`, `cli_main.py`, `app-nodes.js`, `web_ui_index.html`) — 6 findings (`4 Major`, `2 Nit`)
  2. **Deploy Scripts, Systemd Templates & Packaging Auditor** (`install-inferbench.sh`, `install-control.sh`, `bootstrap-agent.sh`, `inferbench-service.sh`, `inferbench-control.service.tmpl`, `inferbench-agent.service.tmpl`, `offline_kit_builder.py`, `ssh_deployer.py`, `AGENTS.md`) — 4 findings (`3 Major`, `1 Nit` contested as stale snapshot)
  3. **Node Agent OTA, Concurrency, Transport & SQLite Auditor** (`agent_api_app.py`, `registrar.py`, `lease_watchdog.py`, `http_node_client.py`, `sqlite_repo.py`, `domain_models.py`, `cli_main.py`) — 4 findings (`2 Major`, `2 Nit`)
  4. **Zero-Context Formal Convergence Auditor** (design doc only, zero code context) — 6 findings (`1 Blocker`, `3 Major`, `2 Nit`)
- **Deduplicated Summary**: **12 Findings** (`1 Blocker`, `9 Major`, `2 Nit`) -> **`11 PROPOSE FIX`**, **`1 CONTEST`**, `0 ESCALATE`, `0 DECLINE`
- **Status**: `resolved` (user accepted一键应用全部 11 项 `PROPOSE FIX`; `R7-F12` contested as stale snapshot; all 11 fixes applied to design doc)

---

## Deduplicated Findings & Resolution Proposals

### [R7-F1] `Blocker` — All-in-One 模式下 `auto_upgrade_agents` 存在“死触发”时序漏洞与启动竞态
- **Source**: R7 Zero-Context Formal Auditor + R7 Control Plane Auditor
- **Affected Scope**: 设计文档 §4.3.1.1 (Lines 287–289), §5 Phase 2 (Lines 438, 444); `cli/main.py:97-108`, `control_api/app.py:45-53`
- **Discrepancy**:
  1. 在 All-in-One 升级流程中，`install-control.sh` 在 Step 4 重启新控制面——此时 `bootstrap-agent.sh --co-located-with-control` 与 `--finalize-handoff` 尚未执行，脱离升级器尚未向 `platform-state.json` 写入 `status: "succeeded"` 且 `.platform-upgrade.lock` 仍被持有。若仅在 `_cmd_serve_control()` 启动瞬间检查 `status == "succeeded"`，正常成功的 All-in-One 升级将**永远不会自动触发**在线 Agent OTA 批次。
  2. `cli/main.py:97-108` 的启动对账运行在 `uvicorn.run()` 绑定监听端口与 FastAPI `_lifespan` 启动 `fleet_observer` **之前**；过早派发 OTA 会导致节点回连下载包时报 Connection Refused，且 `fleet_observer` 尚未刷新在线态会导致在线节点被误判为 `offline` 跳过。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**:
  - 保留 `platform-state.json` **崩溃自愈对账**在 `_cmd_serve_control()`（紧随 `reconcile_orphaned_upgrade_rollouts()`）。
  - 将 **`auto_upgrade_agents` 触发机制**改为双路径幂等收敛：① 脱离升级器在完成控制面 + 同宿 Agent 验收并原子写入 `platform-state.json`（`status="succeeded"`）后，向已就绪的新控制面回调内部端点 `POST /v1/system/platform-upgrade/finalize`（挂 `cluster_token_dependency`）；② FastAPI `_lifespan` 在 `fleet_observer.start()` 与监听就绪后（等待首个心跳同步宽限窗）运行一次性后台检查作为崩溃兜底。两条路径共享持久化 `ota_idempotency_key` 与 `rollout_id == ""` 守卫，保证精确触发一次。

---

### [R7-F2] `Major` — `http_node_client.py` 丢弃扁平 `ErrorEnvelope` 并用 `AGENT_HTTP_{exc.code}` 覆盖语义错误码
- **Source**: R7 Agent & Storage Auditor
- **Affected Scope**: 设计文档 §4.3.1, §4.3.2, Phase 2; `http_node_client.py:54-78, 98-112`
- **Discrepancy**: `_request_json()`（`http_node_client.py:98-112`）在 `urllib.error.HTTPError` 时固定写入 `code=f"AGENT_HTTP_{exc.code}"`，且 `_extract_http_error_detail()` 仅识别 `detail` 或 `error.message`，会丢弃 Node Agent 扁平 `ErrorEnvelope` 中的 `AGENT_BUSY`、`UPGRADE_IN_PROGRESS`、`CO_LOCATED_CONTROL_HOST`、`DOWNGRADE_NOT_ALLOWED` 等语义错误码。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.3.1 与 Phase 2 明确要求更新 `http_node_client.py._request_json()`：优先识别响应体中的扁平 `ErrorEnvelope`（`layer`/`code`/`message`/`retryable`/`hint`），原样保留其 `code`/`message`/`retryable`/`hint` 构造 `NodeTransportError`，仅在非信封响应时回退 `AGENT_HTTP_{exc.code}`。

---

### [R7-F3] `Major` — `POST /v1/nodes/agent-packages/upload` 在校验文件名之前先 `await request.body()` 整包读入内存（OOM 风险）
- **Source**: R7 Control Plane Auditor
- **Affected Scope**: 设计文档 §4.3.1 (Line 255), Phase 2 (Line 440), Phase 3; `routes_nodes.py:103-123`, `app-nodes.js:461-489`
- **Discrepancy**: `routes_nodes.py:118` 在校验文件名之前执行 `raw = await request.body()`；若管理员误将数 GB 的 `inferbench-installer-*.tar.gz` 传至该接口，仍会在返回 `422` 前耗尽 `MemoryMax=4G` 触发 OOM；前端 `app-nodes.js:463-481` 也未在发包前拦截 `inferbench-installer-*`。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.3.1、Phase 2 与 Phase 3 中明确：① `routes_nodes.py:118` 在 `await request.body()` **之前**先校验 `Path(target_name.replace("\\", "/")).name.lower()`，命中 `inferbench-installer-*.tar.gz` 直接返 `422`；② `save_agent_package()` 保留防御性校验并映射 `422`；③ `app-nodes.js:handleAgentPackageUpload()` 在发包前前端拦截并引导至「平台升级」入口。

---

### [R7-F4] `Major` — `POST /v1/system/platform-upgrade` 锁序 TOCTOU 且与批量 Agent OTA 缺少双向互斥
- **Source**: R7 Zero-Context Formal Auditor
- **Affected Scope**: 设计文档 §4.3.1 (Lines 256, 260), §4.3.1.1 (Line 267)
- **Discrepancy**:
  1. `POST /v1/system/platform-upgrade` 先查 `upgrade-readiness`（步骤 ④）再检查 `.platform-upgrade.lock`（步骤 ⑤），存在并发 TOCTOU 窗口。
  2. `POST /v1/nodes/upgrade-rollouts` 未校验 `.platform-upgrade.lock` 或 `platform-state.json` 活跃中间态，允许在平台升级进行中并发发起新的批量 Agent OTA。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.3.1 与 §4.3.1.1 明确：① `POST /v1/system/platform-upgrade` 先校验/获取 `.platform-upgrade.lock` 再评估 `upgrade-readiness`（任一预检失败立即释放锁）；② `POST /v1/nodes/upgrade-rollouts` 在 `.platform-upgrade.lock` 被占用或 `platform-state.json` 处于活跃中间态时拒绝外部请求并返回 `409 PLATFORM_UPGRADE_IN_PROGRESS`（仅豁免内部 `auto_upgrade_agents` 触发）。

---

### [R7-F5] `Major` — `bootstrap-agent.sh:563-573` 模板渲染漏同步 `"__ENV_FILE__"`，且 Phase 1 漏列 Agent 备份/回滚/清理条目
- **Source**: R7 Deploy & Packaging Auditor
- **Affected Scope**: 设计文档 §3.1.3 (Line 70), Phase 1 (Line 422); `bootstrap-agent.sh:257, 480-482, 563-573, 645-662`
- **Discrepancy**:
  1. `bootstrap-agent.sh:573` 当前使用字面替换 `text.replace("/etc/inferbench/agent.env", env_file)`；仅改 `inferbench-agent.service.tmpl:21` 为 `__ENV_FILE__` 而不同步更新 `bootstrap-agent.sh:563-573` 会渲染出非法字面量 unit 文件。
  2. Phase 1 的 `bootstrap-agent.sh` 改动清单遗漏了正文中已要求的 3 项：`BACKUP_DIR` 迁至 `${INSTALL_ROOT}/.upgrade-backup/`（`umask 077`/`chmod 700`）、`rollback()` 执行 `systemctl reset-failed inferbench-agent.service`、`releases/` 轮转保护 `$PREV_TARGET`。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §3.1.3 与 Phase 1 显式补充同步更新 `bootstrap-agent.sh:563-573`（将 `("__ENV_FILE__", env_file)` 加入替换表并移除第 573 行），并补齐 Phase 1 中 `bootstrap-agent.sh` 的上述 3 项改造条目。

---

### [R7-F6] `Major` — All-in-One `--rollback-handoff`（§3.1）遗漏 `node_tokens.json`（`HAD_NODE_TOKENS`）与 `inferbench-agent.service`（`HAD_AGENT_UNIT_FILE`）
- **Source**: R7 Deploy & Packaging Auditor + R7 Zero-Context Formal Auditor
- **Affected Scope**: 设计文档 §3.1.1 (Lines 60, 63); `bootstrap-agent.sh:556-592`
- **Discrepancy**: §3.1.1 的 handoff 元数据与 `--rollback-handoff` 恢复顺序漏列 `HAD_NODE_TOKENS`（`${BACKUP_DIR}/node_tokens.json`）及同宿 `inferbench-agent.service`（`HAD_AGENT_UNIT_FILE`，以及当 `HAD_AGENT_ENV=0` / `HAD_AGENT_UNIT_FILE=0` 时清理新创建的 agent 配置/unit 文件）。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 更新 §3.1.1 Lines 60 与 63，将 `HAD_NODE_TOKENS` 与 `HAD_AGENT_UNIT_FILE` 纳入 handoff 文件与 `--rollback-handoff` 原子恢复/清理链路。

---

### [R7-F7] `Major` — `GET /v1/nodes/agent-packages/{package_ref}/download` 需明确 `X-Protocol-Version` 可选校验规则与缓存 SHA-256 复用
- **Source**: R7 Control Plane Auditor
- **Affected Scope**: 设计文档 §4.3.1 (Lines 249, 258), Phase 2 (Line 440); `control_api/app.py:188-218`, `control_api/service.py:1046-1061`
- **Discrepancy**: 现有 `resolve_agent_package_download()` 仅按 `filename` 匹配且每次下载都重读整包重算 SHA-256；§4.3.1 未明确 `X-Protocol-Version` 在该端点为可选头（保障注册码下载向后兼容）及携带不兼容主版本时的 HTTP 状态码。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.3.1 与 Phase 2 明确：`X-Protocol-Version` 为可选头，提供时校验协议主版本兼容（不兼容返回 `422`）；`resolve_agent_package_download(package_ref)` 同时支持 16 位 hex `package_id` 与 `filename`，直接复用 `.package_index.json` 缓存的 `sha256` 与 `inferbench_version` 并输出 `X-InferBench-Version` 响应头。

---

### [R7-F8] `Major` — `NodeAgentService.capabilities()` 漏输出 `co_located`
- **Source**: R7 Agent & Storage Auditor
- **Affected Scope**: 设计文档 §4.3.2, Phase 2; `registrar.py:146-148`
- **Discrepancy**: `registrar.py:146-148` 同时设置 `is_control_host` 与 `co_located`，但 §4.3.2 仅要求 `NodeAgentService.capabilities()` 输出 `service_manager`/`install_root`/`is_control_host`，导致纯 CLI `--is-control-host` 启动时 `co_located` 保持 `False`。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.3.2 与 Phase 2 明确 `NodeAgentService.capabilities()` 同时输出 `co_located`（与 `bool(self._is_control_host)` 一致）。

---

### [R7-F9] `Major` — `canary_failed` 暂停后执行 `resume` 的状态机语义不明确
- **Source**: R7 Zero-Context Formal Auditor
- **Affected Scope**: 设计文档 §4.2.3 (Lines 233–236, 238, 242)
- **Discrepancy**: 当 `canary_first: true` 且金丝雀节点失败暂停（`canary_failed`）后，允许管理员调用 `resume`，但未定义 `resume` 是顺延下一台 `pending` 节点继续金丝雀验证、直接全并发放开，还是被既有失败数立即再次熔断。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.2.3 明确：`canary_first: true` 时在至少 1 台金丝雀节点进入 `succeeded` 之前始终保持单节点金丝雀模式，管理员在 `canary_failed` 后执行 `resume` 会顺延下一台 `pending` 节点接任金丝雀，并将已确认的暂停计数基线前移（仅后续新增 `failed`/`rolled_back` 达到 `failure_threshold` 才再次熔断）。

---

### [R7-F10] `Major` — `GET /` 替换 `?v=` 会抹掉同版本热修后缀（如 `20261223r55`）
- **Source**: R7 Control Plane Auditor
- **Affected Scope**: 设计文档 §4.4 (Line 382), Phase 3 (Line 449); `web_ui/index.html:10,12,13,2287-2298`
- **Discrepancy**: `index.html` 中本地静态资源已带每文件修订号（如 `?v=20261223r55`），直接覆写为 `?v=<__version__>` 会丢失同版本内的热修缓存破坏能力。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 在 §4.4 与 Phase 3 明确：对本地 `./` `.js`/`.css`/`.svg` 的 `href`/`src` 改写为 `?v=<__version__>-<existing>`（已有 `v=` 时）或 `?v=<__version__>`（无 `v=` 时），既避免双 `?v=` 又保留同版本热修刷新能力。

---

### [R7-F11] `Nit` — 细节契约、行号引用与边界口径收敛（合并 6 项微小修订）
- **Source**: R7 Agent Auditor + R7 Control Plane Auditor + R7 Zero-Context Auditor
- **Affected Scope**: 设计文档 §2.2, §4.1, §4.2.2, §4.2.3, §4.3.1, §4.3.1.1, §4.3.2, Phase 2–3
- **Discrepancy**:
  1. `NodeAgentService.__init__()` 需对 `control_url` 执行 `.strip().rstrip("/")`，防止 `follow_redirects=False` 下出现 `//v1/...`；
  2. §4.1 架构图 `POST http(s)://.../v1/self-upgrade` 应改为 `http://`（对齐 `http_node_client.py:51` 与 §3.1）；
  3. 刷新 3 处代码行号引用：`control_api/app.py:251-257`（`_RevalidatingStaticFiles`）、`control_api/app.py:188-218`（下载端点）、`routes_nodes.py:103-123`（上传端点），并注明 `X-Actor` 为可选头（默认 `human`）；
  4. Phase 3 顺带更新 `app-nodes.js:432-446` 中仍引用 `.run` 的历史文案；
  5. §4.3.1.1 补齐 `409 PLATFORM_NOT_READY` 错误码、流式上传体积上限（如 `4 GiB`，超限返 `413`）及 `platform-state.json.output_tail <= 4096B` 脱敏要求；
  6. §4.2.3 终态括号补充全 `skipped` 场景（`全部为 succeeded 和/或 skipped → completed`）。
- **Category**: `PROPOSE FIX`
- **Proposed Fix**: 一次性同步修正上述 6 处细节。

---

### [R7-F12] `Nit` — 沙箱旧快照 `inferbench_init.py` 显示 `1.4.0`（已核实为快照过时，予以驳回）
- **Source**: R7 Deploy & Packaging Auditor
- **Affected Scope**: 设计文档头部 (Line 4)
- **Discrepancy**: 审查员读取的 `egm_context/inferbench_init.py` 为早期快照（`1.4.0`），但已直接核实本地仓库实时文件 `/Users/hrygo/Documents/InferBench/inferbench/__init__.py` 为 `__version__ = "1.6.1"`。
- **Category**: `CONTEST`
- **Rationale**: 线上仓库实码确为 `1.6.1`，文档基线准确，无需修改。
