# PR #90 严格 EGM 对照审查报告（`feat/inplace-upgrade-batch-agent-ota` @ `acd43c8`）

- **审查对象**：[PR #90: feat(upgrade): 实现原地升级与批量 Agent OTA](https://github.com/hrygo/inferbench/pull/90)（80 files changed, `+10,230 / -1,591`）
- **对照基线**：`docs/architecture/inplace-upgrade-and-batch-agent-ota-design.md`（Round 7 定稿）+ 用户强制要求（Web UI 必须支持上传 All-in-One 包到控制面服务器并触发平台升级）
- **审查结论**：**REQUEST CHANGES（不建议直接合入）** — 发现 **4 项 Blocker**、**4 项 Major**。Agent 侧 OTA 引擎与安装器协同事务核心实现扎实，但完全缺失 All-in-One 平台升级（Web UI 上传 + 控制面自升级联动）全链路，且存在注册码节点 OTA 下载必返 401、打包清单漏文件、回滚漏备 `node_tokens.json` 等实码阻断缺陷。

---

## 1. Blocker 缺陷清单（4 项，必须修复）

### [B1] 完全缺失 Web UI 上传 All-in-One 包并触发平台升级全链路，且现有上传入口存在 OOM 隐患
- **对应设计**：设计文档 §4.3.1、§4.3.1.1、§4.4.5 及用户显式硬要求。
- **实码定位**：
  - PR #90 范围说明主动裁剪了 Web UI 上传 All-in-One 包与控制面自升级。
  - `inferbench/interfaces/control_api/app.py` / `routes_nodes.py`：缺失全部 5 个 `/v1/system/*` 平台升级端点（`GET /v1/system/installer-packages`、`POST /v1/system/installer-packages/upload`、`POST /v1/system/platform-upgrade`、`POST /v1/system/platform-upgrade/finalize`、`GET /v1/system/platform-upgrade/status`）。
  - `inferbench/interfaces/cli/main.py` & `control_api/app.py`：缺失 `platform-state.json` 崩溃自愈对账、FastAPI `_lifespan` 兜底触发 `auto_upgrade_agents`，以及 `POST /v1/nodes/upgrade-rollouts` 与 `.platform-upgrade.lock` 双向互斥（`409 PLATFORM_UPGRADE_IN_PROGRESS`）。
  - `inferbench/interfaces/web_ui/app-upgrade.js` & `index.html`：缺失仅管理员可见的独立「平台升级」面板（上传 `inferbench-installer-<arch>-<version>-<date>.tar.gz`、校验摘要、二次确认、跨控制面重启自动重连的统一进度看板）。
  - **OOM 缺陷**：`inferbench/interfaces/control_api/routes_nodes.py:217-237` 的 `POST /v1/nodes/agent-packages/upload` 仍先执行 `raw = await request.body()` 再调用 `service.save_agent_package()`，未在读取 body 前按文件名拦截 `inferbench-installer-*.tar.gz` 并返回 HTTP `422`；前端 `inferbench/interfaces/web_ui/app-nodes.js:211-244` 的 `handleAgentPackageUpload()` 也未拦截 installer 包。在 `MemoryMax=4G` 下误传 1–2 GB All-in-One 包将触发整包入内存 OOM。
- **修复建议**：
  1. 补齐 5 个 `/v1/system/*` 端点与 `inferbench/application/platform_upgrade.py`（`1 MiB` 流式分块落盘、默认 `4 GiB` 超限返 `413 PAYLOAD_TOO_LARGE`、先取 `.platform-upgrade.lock` 再做降级/权限/磁盘/`upgrade-readiness` 预检、脱离控制面 cgroup/session 升级器、`finalize` + `_lifespan` 双路径按 `ota_idempotency_key` 幂等触发在线 Agent OTA、与 `upgrade-rollouts` 双向互斥）。
  2. 在 `routes_nodes.py:217-237` 的 `await request.body()` **之前**校验文件名，命中 `inferbench-installer-*.tar.gz` 直接返回 HTTP `422`。
  3. 在 `app-upgrade.js` / `index.html` 补齐独立「平台升级」入口、All-in-One 包上传与校验面板、统一进度看板，并在 `app-nodes.js:handleAgentPackageUpload()` 发包前拦截 `inferbench-installer-*`。

### [B2] OTA 下载端点拒绝 24h 注册码节点（Per-Node Bound Token），导致注册码纳管节点 OTA 必返 HTTP 401
- **对应设计**：设计文档 §4.3.1（`GET /v1/nodes/agent-packages/{package_ref}/download` 必须同时放行全局集群令牌、per-node bound token 与 `X-Enrollment-Code`；协议版本不兼容返 `422`）。
- **实码定位**：`inferbench/interfaces/control_api/routes_nodes.py:52-71`。
- **问题根因**：
  - 16 位十六进制 `package_id` 分支（第 52–63 行）仅调用 `service.verify_cluster_token(candidate)`，**未放行 `service.authenticate_node_token(candidate)`**（下方 legacy filename 分支第 134 行已放行）。所有经 PR #79 24 小时注册码接入的节点（使用 per-node bound token）在 `self_upgrade.py:488-503` 拉包时必遭 `401 Unauthorized` 失败。
  - 第 67–71 行在 `X-Protocol-Version` 不兼容时返回 `401`，违背设计契约规定的 `422`。
- **修复建议**：将第 59 行鉴权条件扩展为 `service.verify_cluster_token(candidate) or service.authenticate_node_token(candidate) is not None`，并将协议不兼容状态码修正为 `422`。

### [B3] `CONTROL_PLANE_REQUIRED_PATHS` 遗漏新增的 `app-topology-helpers.js`
- **对应设计**：打包完整性自检门禁（§3.3 / `offline_kit_builder.py`）。
- **实码定位**：`inferbench/adapters/packaging/offline_kit_builder.py:75-120`；对照 `inferbench/interfaces/web_ui/index.html`（已加载 `app-topology-helpers.js`）。
- **问题根因**：PR #90 新增 `inferbench/interfaces/web_ui/app-topology-helpers.js`（96 行），并在 `CONTROL_PLANE_REQUIRED_PATHS` 补充了 `app-compose-helpers.js`、`app-node-cards.js`、`app-upgrade.js`，但漏掉 `app-topology-helpers.js`。
- **修复建议**：将 `"inferbench/interfaces/web_ui/app-topology-helpers.js"` 加入 `CONTROL_PLANE_REQUIRED_PATHS`。

### [B4] `install-control.sh` 静态备份与 All-in-One 协同回滚遗漏 `node_tokens.json` 与本机 Agent systemd unit
- **对应设计**：设计文档 §3.1.1、§3.2 步骤 3 与步骤 5。
- **实码定位**：`deploy/install-control.sh`（`capture_control_backup`、`control_write_handoff`、`restore_control_snapshot_files` 全文未包含 `node_tokens.json` 与 `inferbench-agent.service`）。
- **问题根因**：PR #79 的节点绑定令牌落盘在 `${STATE_DIR}/node_tokens.json`；All-in-One 升级若控制面成功、本机 Agent 失败触发 `--rollback-handoff`，未恢复 `node_tokens.json` 与 `inferbench-agent.service`（或未清理新建 Agent unit）会导致回滚后节点令牌或 unit 状态漂移。
- **修复建议**：在备份、handoff 与恢复流程中补齐 `${STATE_DIR}/node_tokens.json`（`HAD_NODE_TOKENS=1/0`）与 `inferbench-agent.service`（`HAD_AGENT_UNIT_FILE=1/0`）。

---

## 2. Major 缺陷清单（4 项，建议合并前修复）

### [M1] 批量 OTA 路由强制要求 `X-Actor` 请求头（`422 X_ACTOR_REQUIRED`），违背设计契约与既有接口规范
- **实码定位**：`inferbench/interfaces/control_api/routes_nodes.py:345-355`（`create_upgrade_rollout`）、`383-392`（`upgrade_rollout_action`）。
- **问题根因**：设计文档 §4.3.1 与 `routes_nodes.py` 其余全部端点（`upload_agent_package`、`deploy_node_agent`、`collect_preflight`、`delete_node`）均将 `X-Actor` 设为可选并默认回退为 `"human"`。强制 `422` 会破坏未显式传该头的脚本与 curl 调用。
- **修复建议**：缺失或空字符串时默认回退为 `"human"`。

### [M2] `index.html` 静态资源版本号改写丢弃原有 `?v=<rev>` 修订号
- **实码定位**：`inferbench/interfaces/control_api/app.py:242-254`（`_versioned_index_html`）。
- **问题根因**：当前实现剔除原有 `v=<existing>` 后仅写入 `v={__version__}`，未按设计文档 §4.4.1 保留为 `?v={__version__}-{existing}`。同版本内热修前端文件并递增 `rXX` 时会失去缓存破坏效果。
- **修复建议**：存在原有 `v=<existing>` 时改写为 `v={__version__}-{existing}`，无则追加 `v={__version__}`。

### [M3] 控制面 systemd 模板未改为 `__ENV_FILE__` 占位符
- **实码定位**：`deploy/systemd/inferbench-control.service.tmpl:13`（仍为 `EnvironmentFile=-/etc/inferbench/control.env`）与 `deploy/install-control.sh:1901`（字面量替换）。
- **修复建议**：对齐 `inferbench-agent.service.tmpl:21`，改为 `EnvironmentFile=-__ENV_FILE__` 并在 `install-control.sh:1901` 替换为 `"__ENV_FILE__"`。

### [M4] `service.py` 持续膨胀至 2,662 行，且 `app-nodes.js` 残留旧 `.run` 文案与排序逻辑
- **实码定位**：
  - `inferbench/interfaces/control_api/service.py`（+124 行后达 2,662 行）。
  - `inferbench/interfaces/web_ui/app-nodes.js:184-198`（仍展示 `优先 .run`、`inferbench-installer-<arch>-*.run`，且排序优先 `kind === "run"`）。
- **修复建议**：新增平台升级编排独立建模块 `inferbench/application/platform_upgrade.py`（不继续堆叠 `service.py`）；清理 `app-nodes.js:184-198` 旧 `.run` 文案，统一为 canonical `inferbench-agent-<arch>-*.tar.gz`。

---

## 3. 已通过核验的核心实现项

| 维度 | 核验结果 | 实码证据 |
|---|---|---|
| 迁移编号冲突避让 | PASS | 正确使用 `007_upgrade_rollouts.sql`（避让 `006_multi_arm_studies.sql`），`render_role_quickstart()` 同步更新为 `001–007` |
| SQLite CAS 排空锁与心跳隔离 | PASS | `sqlite_repo.py` 实现 `acquire_node_draining_rollout` / `release_node_draining_rollout`，`upsert_node()` 的 `ON CONFLICT` 不覆盖 `draining_rollout_id` |
| Agent OTA 安全与锁序 | PASS | `self_upgrade.py` 实现同 `upgrade_id` 幂等优先于 `.upgrade.lock`、锁内同步原子写 `state.json`、`_NoRedirect` 禁重定向、`Range` 续传 + SHA-256 + 清单校验、`downloading`/`installing` 崩溃对账 |
| 脱离升级器与防 FD 继承 | PASS | `self_upgrade_runner.py` 采用 Python `fcntl.flock(O_CLOEXEC)`、`systemd-run` 兼容 219+、`reset-failed`、`--allow-non-root`；`inferbench-service.sh:153` 关闭非 stdio FD |
| 滚动状态机与金丝雀 | PASS | `agent_upgrade.py` / `agent_upgrade_runtime.py` 实现 `canary_failed` 即刻熔断、`cancelling` 免疫熔断覆盖、`retry-failed` 轮换 `upgrade_id` 与递增 `attempt_count` |
| 控制面脚本停服静态热备 | PASS | `install-control.sh` 实现 `OLD_CONTROL_PORT`/`OLD_CLUSTER_TOKEN` 门禁探针、`ROLLBACK_ARMED`/`BACKUP_COMPLETE`/`CURRENT_SWITCHED` 分阶段回滚、`BACKUP_MANIFEST.json` 校验、`0700` 权限、移除 `EXIT` trap 误删 `BACKUP_DIR` |
| 前端/CLI 800 LOC 规范 | PASS | 全部 17 个 `web_ui/app*.js` 与全部 `cli/*.py` 均 `<= 800` LOC（拆出 `app-upgrade.js`、`app-node-cards.js`、`app-compose-helpers.js`、`app-topology-helpers.js`） |
