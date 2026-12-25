# InferBench 控制面与算力节点存量升级及 Agent 批量一键更新设计方案

- **文档状态**：设计定稿（已通过 EGM Round 1–7 七轮全代码库 4 路对抗审查并完成全部 79 项有效缺陷修复；已并入 Web UI 独立「平台升级」面板与 PR #84 / Round 7 全部实码闭环优化）
- **适用版本**：InferBench `v1.6.0` 及以上（当前仓库基线 `__version__ = "1.6.1"` / `PROTOCOL_VERSION = "1.0"`；仅覆盖 `v1.6.0+` 无缝原地升级与批量 OTA，不考虑 `<= v1.5.x` 历史版本、`.run` 遗留格式及跨代 SSH 批量过渡通道）
- **关联文档**：[docs/architecture.md](../architecture.md) · [docs/deployment.md](../deployment.md) · [deploy/EGM.md](../../deploy/EGM.md) · [inferbench/EGM.md](../../inferbench/EGM.md) · [AGENTS.md](../../AGENTS.md)
- **对抗审查记录**：[Round 1](reviews/goldfish_review_report.md) · [Round 2](reviews/goldfish_review_report_r2.md) · [Round 3](reviews/goldfish_review_report_r3.md) · [Round 4](reviews/goldfish_review_report_r4.md) · [Round 5](reviews/goldfish_review_report_r5.md) · [Round 6](reviews/goldfish_review_report_r6.md) · [Round 7](reviews/goldfish_review_report_r7.md)

## 1. 背景与目标

InferBench 当前已具备离线自包含双架构（`x86_64` / `aarch64`）canonical `.tar.gz` 发行包、`current` 符号链接原子切换、60s 健康检查与失败回滚能力，以及基于 SSH 的单节点 Agent 初始部署能力。但在**已有存量集群（控制面 + 多台已安装 Agent 的算力节点）自 `v1.6.0` 起持续迭代升级**场景下，用户旅程仍存在明显卡点与堵点：

1. 存量控制面与单机 Agent 升级时未自动继承既有运行配置与拓扑模式，且外层入口 `install-inferbench.sh` 会将硬编码默认值透传给子脚本覆盖 `.env` 配置；
2. 控制面升级前缺少在途业务（实验/批量升级/部署/导出）门禁，且缺少“先停旧服、再静态热备 SQLite + `users.json`”、`ROLLBACK_ARMED` 异常自愈与 All-in-One 跨脚本协同回滚机制，存在误杀长压测、回滚丢数据/脑裂及 `EXIT` trap 误删备份风险；
3. 已安装并在线纳管的算力节点 Agent 缺少**免 SSH 原生 OTA 批量一键更新机制**，管理员必须逐台重填 SSH 凭据，在多节点或禁 root SSH 内网环境下阻力极大；
4. 版本漂移（Version Skew）缺少集群级可视汇总，安装包种子库缺少 `inferbench_version` / `protocol_version` 元数据与版本一致性校验，且存在同日热修覆盖、提前污染种子库、`/tmp` 备份溢出与回滚 `start-limit-hit` 死锁隐患。

本方案旨在面向 `v1.6.0+` 实现两大零堵点目标：
- **存量升级无卡点**：控制面（`all` / `control`）与算力节点（`agent`）存量原地升级做到“一行零参数命令、配置全量继承、停服静态热备无损、异常中断自动回滚、在途业务零误杀、All-in-One 协同原子回滚且回滚防死锁”。
- **Agent 批量一键更新**：对已安装 `v1.6.0+` Agent 的服务器提供**纯免 SSH 原生 OTA 单通道**批量一键更新能力，支持版本漂移自动发现、金丝雀灰度、受控并发流式分发、全窗口租约保护、失败熔断与自动回滚，并在 Web UI、CLI 与 Agent Skills 三端 100% 闭环（离线节点明确标识为 `offline`，待上线后重试或复用既有单机 SSH 部署入口）。

## 2. 行业最佳实践与现状卡点诊断

### 2.1 行业最佳实践基准
结合 Kubernetes 控制面/节点滚动升级规范与工业级 Fleet OTA 体系，离线内网算力集群升级应遵循以下原则：
1. **控制面先行与版本偏移治理**：始终先升级控制面、再滚动升级节点；控制面保持协议主版本兼容（`PROTOCOL_VERSION`），并在管理面显式暴露全集群版本漂移。
2. **配置与程序彻底解耦**：运行态数据、环境文件与版本化代码/运行时隔离，存量升级默认继承既有实例配置（含 `http`/`https` 回调协议与自定义键），避免手工重填导致配置漂移。
3. **原子切换 + 独立看门狗 + 防死锁回滚**：流式下载校验 SHA-256 与清单元信息后原子切换，由**独立于被升级进程之外的看门狗**验收新进程与目标版本号；回滚前执行 `systemctl reset-failed` 与静态库恢复，杜绝半截状态。
4. **分批灰度与健康门禁**：严禁全量并发重启，采用「金丝雀验证 → 受控并发滚动 → 失败自动熔断」策略，并在升级前强制完成双目录磁盘空间、写权限与全窗口业务租约保护。
5. **免凭据原生自升级单通道**：`v1.6.0+` 全量节点原生内置受限白名单 `/v1/self-upgrade` 端点，复用既有 `X-Cluster-Token` 鉴权与控制面内部流式下载端点，严禁通用 shell 与任意外链 URL。

### 2.2 本项目现状卡点与源码根因

| 编号 | 维度 | 源码定位与现状问题 | 用户旅程卡点与风险 |
|---|---|---|---|
| G1 | 控制面与统一入口配置继承缺陷 | `install-inferbench.sh` 无条件透传默认端口/托管方式/`node-id`/`advertise-host` 且纯 `agent` 模式强制要求 `--control-url`/`--token`；`install-control.sh` 在读取 `control.env` 前即解析 `AGENT_KITS_DIR` 并播种，且 Line 730 硬编码 `http://` | 零参数升级会静默覆盖自定义端口/地址/模式，或直接退出码 2 失败 |
| G2 | All-in-One 同宿回滚脑裂 | `install-inferbench.sh` 未传 `--mode` 默认 `all`；All-in-One 主机控制面与本机 Agent 共享 `${INSTALL_ROOT}/current`，缺少跨进程回滚交接契约 | 本机 Agent 失败回滚会删除正在运行的控制面目录；OTA 误触同宿 Agent 会覆盖 `current` |
| G3 | 双端配置继承与模板硬编码缺陷 | `bootstrap-agent.sh` Line 12 提前绑定 `NODE_ID`、强制重传 `--control-url`/`--token`；`inferbench-agent.service.tmpl:21` 硬编码 `EnvironmentFile=-/etc/inferbench/agent.env` 且 `inferbench-control.service.tmpl:13` 硬编码 `EnvironmentFile=-/etc/inferbench/control.env`；需将本机明文健康探测协议与远端 `INFERBENCH_CONTROL_URL` 协议彻底解耦 | 存量升级命令冗长；控制面与 Agent 自定义 `--env-dir` 均不生效；漏传参数注册僵尸节点 |
| G4 | 在途门禁、备份权限、`EXIT` trap 与回滚死锁 | `install-control.sh` 无在途门禁、无 `df` 预检、不备份 `users.json`、将 `BACKUP_DIR` 放 `/tmp` 且 Lines 426-430 `EXIT` trap 无条件 `rm -rf "$BACKUP_DIR"`；脚本 `umask 022` 且中断不自动回滚；控制面与 Agent 回滚均未调用 `systemctl reset-failed` | 误杀在途压测；备份退出即删或全局可读；`set -e` 中途退出停机不回滚；回滚触发 `StartLimitBurst=5` 永久死锁 |
| G5 | 包元数据、提前播种与同日覆盖 | `offline_kit_builder.py` 的 `kit_manifest.json` 缺少 `inferbench_version`/`protocol_version`，`_inspect_agent_archive()` 未核对版本一致，产物名无版本号，`CONTROL_PLANE_REQUIRED_PATHS` 缺文件；`install-control.sh` 提前播种且 Lines 911-914 冗余拷贝大 installer | 打包漏文件；同日热修构建与落盘均原地覆盖；控制面回滚后种子库残留新包 |
| G6 | 版本漂移无感知与静态缓存错配 | `web_ui/app-nodes.js` 将 `agent_version` 折叠在详情灰标内；`web_ui/index.html` 虽已为静态资源硬编码 `?v=20261222rXX` 且 `control_api/app.py:251-257` 的 `_RevalidatingStaticFiles` 已设 `Cache-Control: no-cache`，但 `StaticFiles(html=True)` 静态直出 `index.html`，升级后无法自动按 `__version__` 刷新资源查询串 | 管理员看不到集群漂移分布；控制面升级后代理或浏览器仍可能复用旧 JS 缓存 |
| G7 | 无免 SSH 原生批量 OTA | `agent_api/app.py` 无 `/v1/self-upgrade` 端点，`cli/main.py` / `NodeAgentService.__init__` / `registrar.py` 未接入运行时路径与 `last_upgrade` 上报；`inferbench-service.sh:150` 启动守护进程未关闭非 stdio FD | 已在线纳管节点每次升级需逐台输 SSH 密码；`process` 模式可能发生 FD 继承锁死 |
| G8 | 升级不感知业务租约与 TOCTOU 竞态 | 部署与重启流程不校验 `active_lease`/`running_jobs`，无排空态、跨批次节点互斥及异步下载窗口内的新租约拦截 | 误升正在压测的节点或在下载窗口新接入压测后被强杀 |
| G9 | 磁盘校验盲区与看门狗不验版本 | `bootstrap-agent.sh` 仅检查 `INSTALL_ROOT` 固定 `2048 MiB` 不检查 `WORK_DIR`；看门狗仅验 `/v1/health` 返回 `ok` 不核对目标版本号；release 清理未钉住 `PREV_TARGET` | 同分区解压写满磁盘；旧进程残留或软链异常时误判成功；可能误删回滚目标 |

## 3. 存量升级更新全链路完善设计（解决 G1–G5、G9）

### 3.1 零参数存量升级与配置继承规则
在 `deploy/install-inferbench.sh`、`deploy/install-control.sh` 与 `deploy/bootstrap-agent.sh` 中统一实现**存量态自动感知**（各脚本保持单文件独立可执行形态，无需外部 Shell helper 依赖），参数生效严格遵循三级优先级：

```
CLI 显式传参  >  既有环境与运行元数据 (*.env / run/*.manager / dsh-client.env)  >  脚本内置默认值
```

**安全前置 `.env` 解析约定**：解压归档拿到 `$RUNTIME_PYTHON` 之前，凡需提前读取 `${ENV_DIR}/control.env` 或 `${ENV_DIR}/agent.env` 的脚本均使用**安全纯 POSIX Bash 键值解析函数**（`IFS='=' read -r k v`，仅接受白名单 `INFERBENCH_*` 键并剥离首尾单/双引号，严禁 `source` 或 `eval`），既无 `$RUNTIME_PYTHON` 未解包依赖，又杜绝 shell 注入。

1. **统一入口全参数继承与 All-in-One 跨进程协同事务（`deploy/install-inferbench.sh`）**：
   - **全参数 `*_EXPLICIT` 防覆盖**：不仅增加 `MODE_EXPLICIT`，还为所有透传参数（`CONTROL_PORT`、`AGENT_PORT`、`SERVICE_MANAGER`、`NODE_ID`、`ADVERTISE_HOST`、`CONTROL_URL`、`TOKEN` 等）引入 `*_EXPLICIT` 标记；**未由 CLI 显式指定的参数绝不向子脚本透传默认值**，避免覆盖子脚本的 `.env` 继承。同时在执行 `release_port_guard.py`、`capture_node_observation`、`wait_for_node` 前，用安全纯 Bash 解析函数从既有 `control.env` / `agent.env` 读取真实端口、URL 与 `NODE_ID`。
   - **模式自动推导与纯 `agent` 存量放行**：未显式传 `--mode` 时按 `control.env` / `agent.env` 自动推导（两者皆存在 → `all`；仅 `control.env` → `control`；仅 `agent.env` → `agent`；均不存在 → `all`）。当 `MODE="agent"` 且 `${ENV_DIR}/agent.env` 存在（存量升级态）时，放宽 `install-inferbench.sh:154-163` 对 `--control-url` 与 `--token` 的必填检查，自动从 `agent.env` 回填供后续 `wait_for_node` / `show_association` 使用。
   - **All-in-One 跨进程交接与协同回滚事务**：`install-control.sh` 新增 `--defer-finalize`、`--handoff-file <path>`、`--finalize-handoff <path>`、`--rollback-handoff <path>`：
     - `all` 模式下，`install-inferbench.sh` 在 `${STATE_DIR}/backups/` 下以 `0600` 权限创建持久化 handoff 文件（**绝不放在会被 `EXIT` 清理的 `SCRATCH_DIR` 中**），调用 `install-control.sh --defer-finalize --handoff-file <path>`，使 `install-control.sh` 完成控制面切换与验收后**暂缓 `$AGENT_KITS_DIR` 播种与旧包/旧备份轮转**，并将 `BACKUP_DIR`、`PREV_TARGET`、`PREV_MANAGER`、`HAD_*`、`HAD_NODE_TOKENS`、`HAD_AGENT_ENV`、`AGENT_ENV_PATH`、`HAD_AGENT_UNIT_FILE`、`NEW_REL_DIR`、`AGENT_KITS_DIR` 等元数据写入 handoff 文件；
     - 随后调用 `bootstrap-agent.sh --co-located-with-control`（显式跳过 release 解压发布、`current` 切换、`rm -rf "$REL_DIR"`、`releases/` 清理，并**禁用自身 `ROLLBACK_ARMED` 独立回滚分支**，失败时仅清理自身临时目录并原样返回非零退出码，直接复用已切换的 `current`）并执行 `wait_for_node`；
     - 全部通过后调用 `install-control.sh --finalize-handoff <path>` 完成种子库写入、轮转并删除 handoff 文件；
     - 若本机 Agent 安装、健康检查、`wait_for_node` 失败或收到中断信号，由 `install-inferbench.sh` 统一调用 `install-control.sh --rollback-handoff <path>` 编排全量协同回滚：**停本机 Agent → 停新控制面 → 按 handoff 完整恢复 SQLite、`users.json`、`node_tokens.json`（当 `HAD_NODE_TOKENS=1`）、`control.env`、`dsh-client.env`、控制面与本机 Agent systemd unit（`HAD_AGENT_UNIT_FILE=1` 恢复、`0` 则删除新建 unit）、`bin/*`、`run/*` 及 `${BACKUP_DIR}/agent.env`（`HAD_AGENT_ENV=1` 恢复、`0` 则删除新建 `agent.env`） → 清 `-wal`/`-shm` → 切回旧 `current` → 双服务 `systemctl reset-failed` → 重启旧控制面与旧 Agent**，杜绝双回滚竞争、跨脚本脑裂与种子库污染。
2. **控制面配置全量继承（`deploy/install-control.sh`）**：
   - 使用安全纯 Bash 解析函数在 `AGENT_KITS_DIR` 解析前读取既有 `${ENV_DIR}/control.env`，并在应用 CLI 覆盖前先保存 `OLD_CONTROL_PORT` 与 `OLD_CLUSTER_TOKEN` 专供步骤 1 门禁探针使用。
   - 未由 CLI 显式指定的配置项全量继承：`INFERBENCH_CLUSTER_TOKEN`、`INFERBENCH_CONTROL_PORT`、`INFERBENCH_STATE_DIR`、`INFERBENCH_AGENT_PACKAGES_DIR`、`INFERBENCH_ADVERTISED_CONTROL_URL`（完整保留原 `http`/`https` scheme、端口与路径，移除 Line 730 `http://` 硬编码）、`INFERBENCH_USER_TOKENS_FILE`、`INFERBENCH_ADMIN_NAME`、`INFERBENCH_INSTALL_ROOT`、`INFERBENCH_ENV_DIR`、`INFERBENCH_SERVICE_MANAGER`；管理员手工追加的其他 `INFERBENCH_*` 键在写回时原样保留。
   - `deploy/systemd/inferbench-control.service.tmpl:13` 将硬编码 `EnvironmentFile=-/etc/inferbench/control.env` 改为模板占位符 `EnvironmentFile=-__ENV_FILE__`（与 Agent 模板保持一致），并同步更新 `deploy/install-control.sh:847` 将字面替换 `text.replace("/etc/inferbench/control.env", env_file)` 改为 `"__ENV_FILE__"` 替换，支持任意自定义 `--env-dir`。
   - 未显式传 `--service-manager` 时继承 `${RUN_DIR}/inferbench-control.manager`；未显式传 `--dsh-group` 时继承 `dsh-client.env` 原属组。
3. **Agent 配置全量继承与运行时路径持久化（`deploy/bootstrap-agent.sh` & `deploy/systemd/inferbench-agent.service.tmpl`）**：
   - `inferbench-agent.service.tmpl:21` 将硬编码的 `EnvironmentFile=-/etc/inferbench/agent.env` 改为模板占位符 `EnvironmentFile=-__ENV_FILE__`，并同步更新 `deploy/bootstrap-agent.sh:563-573`（将 `("__ENV_FILE__", env_file)` 加入替换表并移除第 573 行字面替换），支持任意自定义 `--env-dir`；
   - `bootstrap-agent.sh` 为全部可配置参数引入 `*_EXPLICIT` 标记（移除 Line 12 提前绑定 `NODE_ID="$(hostname -s)"` 的写法），并在 `agent.env` 中持久化运行时路径元数据：`INFERBENCH_INSTALL_ROOT`、`INFERBENCH_ENV_DIR`、`INFERBENCH_SERVICE_MANAGER`；
   - 新增 `--upgrade`、可选 `--expected-version <ver>`（未传时默认读取包内 `kit_manifest.json` 的 `inferbench_version`）与 `--co-located-with-control` 开关（检测到既有 `${ENV_DIR}/agent.env` 时自动进入存量升级模式）。存量升级模式下 `--control-url` 与 `--token/--token-file` 不再必填，未显式传参时自动继承：
     - `INFERBENCH_CONTROL_URL`（完整保留原有 `http://` 或 `https://` scheme、端口与路径）；**本机健康探测协议与控制面协议彻底解耦**：`bootstrap-agent.sh:605` 固定使用明文 `LOCAL_HEALTH_SCHEME="http"` 探测 `http://127.0.0.1:${AGENT_PORT}/v1/health`（与 `inferbench-agent.service.tmpl:22` 明文监听一致，绝不因控制面 HTTPS 触发 TLS 握手误回滚）；
     - `INFERBENCH_CLUSTER_TOKEN`、`INFERBENCH_NODE_ID`、`INFERBENCH_HOST_IP`、`INFERBENCH_VENDOR`、`INFERBENCH_AGENT_PORT`、`INFERBENCH_WORK_DIR`、`INFERBENCH_IS_CONTROL_HOST`、`INFERBENCH_NODE_ROLES`、`INFERBENCH_INSTALL_ROOT`、`INFERBENCH_ENV_DIR`、`INFERBENCH_SERVICE_MANAGER` 及其他自定义 `INFERBENCH_*` 键；
     - 托管方式自动继承 `${RUN_DIR}/inferbench-agent.manager`。

**存量升级命令体验（`v1.6.0+`）**：
```bash
# 控制面 / All-in-One / 纯 Agent 统一入口存量升级（自动识别原 mode、端口、state-dir、协议与 token）
tar -xzf inferbench-installer-x86_64-<version>-<date>.tar.gz deploy/install-inferbench.sh
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz

# 独立算力节点 Agent 手动存量升级（通常直接由控制面批量 OTA 完成）
tar -xzf inferbench-agent-aarch64-<version>-<date>.tar.gz deploy/bootstrap-agent.sh
sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-aarch64-<version>-<date>.tar.gz
```

### 3.2 控制面升级五步安全切换、在途门禁与无损回滚
在 `inferbench/interfaces/control_api/app.py` 中新增专用集群令牌鉴权依赖 `_verify_cluster_token`（`cluster_token_dependency = [Depends(_verify_cluster_token)]`，使用 `hmac.compare_digest` 常量时间比对原始集群 Token，拒绝普通个人 Token），并在 `app.py` 中紧邻 `/v1/health` 注册内部只读门禁端点 `GET /v1/system/upgrade-readiness`（挂 `cluster_token_dependency`），返回 `{ready, running_experiments, active_rollouts, active_deployments, active_exports}`。

`install-control.sh` 严格按以下 **5 步** 执行存量升级，彻底消除备份写入窗口、异常中断停服、备份越权可读、种子库回滚污染与回滚死锁：

1. **步骤 1 — 磁盘预检与在途业务门禁**：
   - 预检 `INSTALL_ROOT` 与 `STATE_DIR` 可用空间（`STATE_DIR` 至少预留当前 `inferbench.db` + `telemetry.db` 总大小 `2x` 及基础余量 `>= 1024 MiB`，`INSTALL_ROOT` 按 4.2.2 节公式校验）。
   - 若旧控制面进程存活，使用包内 Python 调本机 `GET http://127.0.0.1:${OLD_CONTROL_PORT}/v1/system/upgrade-readiness`（固定携带 `OLD_CLUSTER_TOKEN`，不受本次 `--port` / `--token` CLI 覆盖影响）：
     - 若 `ready == false`，默认拒绝升级（退出码 `3`），打印在途实验/批量升级/部署/导出清单，提示等待完成或显式传入 `--force-restart-running`；
     - 若旧进程存活但门禁接口超时或 5xx，默认 **fail-closed**（退出码 `3`，需 `--force-restart-running` 放行）；
     - 若旧控制面进程已停止，跳过门禁继续。
2. **步骤 2 — 武装分阶段自动回滚并停止旧控制面进程**：
   - 置位 `ROLLBACK_ARMED=1` 并初始化分阶段守卫 `BACKUP_COMPLETE=0`、`CURRENT_SWITCHED=0`（`install-control.sh` 与独立模式下的 `bootstrap-agent.sh` 均在 `EXIT` trap 中检查 `ROLLBACK_ARMED` 并防递归；`--co-located-with-control` 模式下 `bootstrap-agent.sh` 禁用自身回滚分支，仅在 60s 健康验收通过后置 `ROLLBACK_ARMED=0`）；
   - 先停旧控制面进程，确保数据库零新写入，彻底消除“热备后到停服前”的写入丢失窗口。
3. **步骤 3 — 静态 SQLite 备份与全量配置快照（迁出 `/tmp`、`0700` 最小权限且免受 `EXIT` trap 误删）**：
   - `BACKUP_DIR` 迁出 `${TMPDIR:-/tmp}`，固定落盘至 `${STATE_DIR}/backups/pre-upgrade-${OLD_VERSION}-${TS}/`；创建目录与写入 SQLite/配置快照时强制使用 `umask 077` / `chmod 700`（严防脚本顶层 `umask 022` 导致 SQLite 快照全局可读）；
   - **修正 `EXIT` trap**：从 `install-control.sh:426-430` 的 `cleanup_control_install()` 中移除 `rm -rf "$BACKUP_DIR"`（仅清理 `$STAGE_DIR`）；
   - 使用包内 Python 调用 `sqlite3.Connection.backup()` 完整备份 `inferbench.db` 与 `telemetry.db`，并同步以 `0600` 权限快照 `users.json`、`${STATE_DIR}/node_tokens.json`（如存在，记录 `HAD_NODE_TOKENS=1/0`）、`control.env`、`dsh-client.env`、systemd unit、`bin/*` 与 `run/*`；若 `${ENV_DIR}/agent.env` 存在，一并以 `0600` 权限快照至 `${BACKUP_DIR}/agent.env`（并在 `--handoff-file` 记录 `HAD_AGENT_ENV=1` 与 `AGENT_ENV_PATH`，否则记录 `HAD_AGENT_ENV=0`，供 All-in-One `--rollback-handoff` 原子恢复）；全部快照落盘校验完成后置位 `BACKUP_COMPLETE=1`。
4. **步骤 4 — 原子切换 `current` 并启动新控制面**：切换符号链接后立即置位 `CURRENT_SWITCHED=1`，更新 systemd unit（如变更）并启动新版本控制面。
5. **步骤 5 — 60s 版本级健康看门狗、延迟播种与分阶段防死锁回滚**：
   - **区分两端 `/v1/health` 契约**：控制面看门狗从新包 `kit_manifest.json` 读取 `inferbench_version`，要求控制面 `/v1/health` 返回 HTTP 200、`status == "ok"` 且 `version == expected_version`（且进程 PID 为新 PID）；而 Node Agent 看门狗要求 Agent `/v1/health`（`agent_api/app.py:326-330`）返回 HTTP 200、`ok is True` 且 `agent_version == expected_version`；
   - 验收通过后置 `ROLLBACK_ARMED=0`；独立 `control` 模式随后执行 `$AGENT_KITS_DIR` 写入与旧包/旧备份轮转（每架构保留最新 2 个版本）；`all` 模式下传入 `--defer-finalize` 后延后至 `install-inferbench.sh --finalize-handoff`（本机 Agent 亦验收通过后）执行；
   - **分阶段防死锁失败回滚**：
     - 若 `BACKUP_COMPLETE=0` 且 `CURRENT_SWITCHED=0`（步骤 2 或步骤 3 中途异常退出，线上文件与 `current` 未修改）：跳过快照恢复与 `current` 切换，直接执行 `systemctl reset-failed inferbench-control.service >/dev/null 2>&1 || true` 并重启原控制面验收；
     - 若 `BACKUP_COMPLETE=1`：先停止新控制面 → 校验备份目录完整性 → 原子恢复 `inferbench.db`、`telemetry.db`、`users.json`、`node_tokens.json`（当 `HAD_NODE_TOKENS=1`）与配置快照并清理残留 `-wal`/`-shm` → 仅当 `CURRENT_SWITCHED=1` 时切回旧 `current` → 强制执行 `systemctl reset-failed inferbench-control.service >/dev/null 2>&1 || true`（防止耗尽 `StartLimitBurst=5` 导致 `start-limit-hit` 永久卡死）→ 重启旧服并验收；
   - **旧 release 清理防误删**：`install-control.sh` 与 `bootstrap-agent.sh` 执行 `releases/` 轮转清理时，始终显式豁免当前 `CURRENT_TARGET` 与上一版本 `PREV_TARGET`；
   - **升级后引导**：成功后自动查询 `/v1/nodes/upgrade-plan` 并在终端打印可升级节点汇总与一键命令提示。

### 3.3 安装包元数据与种子库治理（Canonical `.tar.gz` 单轨）
1. **对齐 `kit_manifest.json`、版本化产物命名与打包清单**（`inferbench/adapters/packaging/offline_kit_builder.py`）：
   - 保留既有 `"built_at"` 字段（Line 639），强制新增 `"inferbench_version": __version__` 与 `"protocol_version": PROTOCOL_VERSION`；
   - `OfflineKitBuilder.build()`（Lines 331, 337）产物归档命名纳入版本号：`f"{profile_spec.prefix}-{arch}-{__version__}-{ts}.tar.gz"`，从源头杜绝同日构建（如 `v1.6.0` 与 `v1.6.1`）在输出目录互相覆盖；
   - `_inspect_agent_archive()` 强制校验嵌入式双架构 Agent 包的 `inferbench_version == __version__`（不一致直接阻断构建）；
   - 更新 `CONTROL_PLANE_REQUIRED_PATHS`（Lines 75-118），显式补齐 `005_inference_service_routing_fields.sql`、`006_upgrade_rollouts.sql` 与 `app-upgrade.js`，并同步更新 `render_role_quickstart()`（Lines 684, 802）中硬编码的 `001–004` 迁移范围文案。
2. **种子库索引、原子缓存与 SemVer 2.0.0 排序**（`inferbench/adapters/transport/ssh_deployer.py`）：
   - `discover_agent_packages()` 仅索引 canonical `.tar.gz` Agent 包，读取 `kit_manifest.json` 并计算 `sha256`（缓存在 `.package_index.json`，键为 `filename + size + mtime`；缓存写入采用 `tempfile + os.replace` 原子替换，对只读目录 best-effort 忽略 `OSError`）；
   - **保留既有返回键**：在保留 `filename`、`path`、`arch`、`kind`、`size_bytes`、`mtime` 全部既有字段（兼容 `resolve_agent_package()`）基础上，扩充 `package_id`（`sha256[:16]`）、`inferbench_version`、`protocol_version`、`sha256`、`role`、`self_contained`；
   - `resolve_agent_package()`（Lines 174, 187）收敛为精确架构匹配（移除 `"unknown"` 兜底）并将缺包提示修正为 `inferbench-agent-{want_arch}-*.tar.gz`；
   - 版本比较遵循 **SemVer 2.0.0**（剥离前导 `v`，正确排序 prerelease 如 `1.6.0-rc.1 < 1.6.0`），排序键为 `(arch_match, parse_semver(inferbench_version), mtime)`。
3. **种子库校验与去冗余**（`deploy/install-control.sh`）：
   - 同步更新 `validate_embedded_agent_bank()`（Line 181）：校验归档命名（支持 `inferbench-agent-${arch}-${VERSION}-${DATE}.tar.gz`）、`kit_manifest.json` 完整性及 `inferbench_version` 与控制面版本一致；
   - 移除 Lines 911-914 将大体积 `installer` 归档冗余 `cp -f` 到 `${INSTALL_ROOT}/kits/` 的逻辑。

## 4. 已安装 Agent 批量一键更新机制设计（解决 G6–G8）

### 4.1 总体架构：纯免 SSH 原生 OTA 单通道（`v1.6.0+`）

```text
[Web UI / CLI / AI Agent]
        │  1. GET  /v1/nodes/upgrade-plan          (版本漂移扫描 + 节点分类 + 租约预检)
        │  2. POST /v1/nodes/upgrade-rollouts      (确认批次: 金丝雀 / 并发 / 租约策略 / 熔断)
        ▼
[Control Plane: AgentUpgradeService]
   ├── 统一流式包分发端点 (app.py:188-218 扩展): GET /v1/nodes/agent-packages/{package_ref}/download (兼容 filename 与 package_id；放行全局集群令牌 / per-node bound token / X-Enrollment-Code，FileResponse 分块 + Range)
   │
   └── 免 SSH 原生 OTA 单通道 (面向全部 v1.6.0+ 在线独立算力节点)
          └── POST http://<host_ip>:<agent_port>/v1/self-upgrade (_auth_strict_protocol, 含 size_bytes)
                   │
                   ▼
          [Node Agent] 全局单向锁序(_upgrade_lock -> _watchdog -> _jobs_lock) 同步预检 -> 置位 _upgrade_in_progress 并同步落盘 state.json -> 202
                   │   异步流式下载至 <work_root>/upgrades/<upgrade_id>/ (禁重定向 + Range 续传 + 整包 SHA-256 + 清单校验)
                   │   二次复核租约空闲(不空则写 AGENT_BUSY) -> 清理历史失败瞬态单元 -> 拉起【独立 cgroup / session 脱离升级器】
                   ▼
          [Detached Upgrader] Python fcntl.flock(O_CLOEXEC) 全程持锁 -> 执行 bootstrap-agent.sh(透传全部实例路径) --upgrade
                   │   原子切换 current -> 重启服务(关非stdio FD) -> 60s 看门狗(ok==True && agent_version==target) -> 失败回滚
                   │   原子写入 <work_root>/upgrades/state.json 终态(脱敏 <=4096B) -> 清理临时包并释放锁
                   ▼
          [Control Plane Verifying] 结合心跳/探测(agent_version==target && online) + 每3s 轮询 /v1/self-upgrade/status 收敛终态
```

### 4.2 关键工程设计细节

#### 4.2.1 脱离式升级器、防 FD 继承全周期锁、实例路径透传与重启竞态消除
`deploy/systemd/inferbench-agent.service.tmpl` 配置了 `KillMode=control-group` 与 `StartLimitIntervalSec=120`、`StartLimitBurst=5`（注：在 CentOS 7 / RHEL 7 的 systemd 219 上，既有 unit 模板的 `StartLimitIntervalSec`/`TasksMax`/`MemoryMax` 会打印无害告警并被忽略，不阻断服务启动与 OTA）。脱离式升级器按双托管模式隔离执行：

1. **systemd 模式（兼容 systemd 219+，含 CentOS 7 / RHEL 7）**：
   - Agent 拉起 `systemd-run` 前先在外部清理历史失败瞬态单元：`systemctl reset-failed "inferbench-agent-upgrade-*.service" >/dev/null 2>&1 || true`；
   - 不使用要求 systemd `>= 236` 的 `--property=CollectMode=...`，改为标准兼容命令：
     ```bash
     systemd-run \
       --unit="inferbench-agent-upgrade-${UPGRADE_ID}" \
       --description="InferBench Agent Self-Upgrade ${UPGRADE_ID}" \
       --no-block \
       /bin/bash "${WORK_ROOT}/upgrades/${UPGRADE_ID}/run-upgrade.sh"
     ```
2. **process 模式（容器 / 非 root 环境）**：
   - 使用 `subprocess.Popen(..., start_new_session=True, stdin=DEVNULL, stdout=log_fh, stderr=STDOUT, close_fds=True)` 在独立 session 中拉起 `run-upgrade.sh`，不受 `inferbench-service agent stop`（仅发信号给主 PID）影响。
3. **`run-upgrade.sh` 防 FD 继承全周期持锁与显式实例路径透传**：
   - **防 FD 继承死锁（`O_CLOEXEC` 双保险）**：`run-upgrade.sh` **严禁使用原生 Bash FD `flock`**（无 `O_CLOEXEC` 会被 `process` 模式重启后的 `inferbench agent` 永久继承导致死锁），强制使用包内 Python 包装器以 `fcntl.flock`（PEP 446 默认 `O_CLOEXEC`）全程持有 `${WORK_ROOT}/upgrades/.upgrade.lock` 并调用 `bootstrap-agent.sh`；同时在 `deploy/inferbench-service.sh:150` `start_process()` 启动 `nohup` 前显式关闭非 stdio 文件描述符；
   - **显式路径透传**：`NodeAgentService` 生成 `run-upgrade.sh` 时，显式向 `bootstrap-agent.sh` 透传当前实例的 `--install-root`、`--work-dir`、`--env-dir`、`--service-manager`、`--expected-version`（以及非 root 时的 `--allow-non-root`），避免自定义目录或非 root `process` 模式回退到默认 `/opt/inferbench` / `/etc/inferbench`；
   - `bootstrap-agent.sh` 内部 `BACKUP_DIR` 固定位于 `${INSTALL_ROOT}/.upgrade-backup/`（`umask 077` / `chmod 700`），看门狗校验本机 Agent `/v1/health` 返回 `ok is True` 且 `agent_version == expected_version`，失败回滚前强制 `systemctl reset-failed inferbench-agent.service`；退出后包装器捕获退出码与脱敏日志尾部（上限 `4096` 字节，统一抹除 `INFERBENCH_CLUSTER_TOKEN`、`X-Cluster-Token`、`Authorization` 与私钥片段），原子写入 `state.json` 终态，清理临时包并释放锁。
4. **消除首次心跳与 `state.json` 终态竞态**：
   - 控制面在 `verifying` 阶段**不依赖首次心跳的 `last_upgrade` 终态**：以「心跳/探测确认 `agent_version == target_version` 且 `status == online`」作为成功主判据，并以每 `3s` 轮询 `GET /v1/self-upgrade/status`（超时上限 `180s`）同步采集 `rolled_back`、`error_code`、`finished_at` 与 `output_tail`；若 `state.json` 变为 `rolled_back`/`failed` 或 180s 超时，则转入对应失败/回滚终态。

#### 4.2.2 零通用 Shell 白名单安全、全局锁序防 TOCTOU、全态启动对账与磁盘公式
1. **严格白名单入参 & 防路径穿越**：
   - `POST /v1/self-upgrade` 仅接受固定 JSON 契约（禁止传入任意 URL 或 shell 命令）：
     ```json
     {
       "upgrade_id": "upg_0123456789ab",
       "package_id": "a1b2c3d4e5f67890",
       "expected_sha256": "<64-hex>",
       "target_version": "1.6.1",
       "size_bytes": 419430400,
       "allow_downgrade": false
     }
     ```
   - 路径参数强正则校验：`upgrade_id` 必须匹配 `^upg_[a-z0-9]{12,32}$`，`package_id` 必须匹配 `^[a-f0-9]{16}$`，否则返回 `422 INVALID_IDENTIFIER`。
   - **下载源强绑定与安全流式下载**：Agent 在 `NodeAgentService.__init__()` 中对 `control_url` 执行 `.strip().rstrip("/")` 规范化后，仅允许拼接 `${control_url}/v1/nodes/agent-packages/${package_id}/download`（防止 `follow_redirects=False` 下出现双斜杠 `//v1/...`），携带 `X-Cluster-Token` + `X-Protocol-Version` 且强制 **`follow_redirects=False`**（防 302 泄露 Token / SSRF）；连接超时 `15s`、单次读超时 `60s`、总超时 `600s`，最多 3 次指数退避重试；支持 `Range` 续传（遇 `200 OK` 截断覆写暂存文件，遇 `206 Partial Content` 追加写入，下载完成后对完整落盘文件统一计算 SHA-256 校验）。
2. **同宿隔离、全局单向锁序防 TOCTOU 与全态启动对账**：
   - 若 `is_control_host == true`，立即拒绝并返回 `409 CO_LOCATED_CONTROL_HOST`；
   - **严格幂等规则**：相同 `upgrade_id` 无论当前处于活跃中间态还是已终态（`succeeded` / `failed` / `rolled_back`），均严格幂等返回 `202` 与当前状态，**绝不重跑已终态的 `upgrade_id`**（重试升级由控制面生成新 `upgrade_id` 触发）；
   - **全局单向锁序（消除死锁反转与 TOCTOU）**：在 `NodeAgentService` 中确立严格单向加锁顺序 **`self._upgrade_lock` → `self._watchdog` → `self._jobs_lock`**（`_stop_job()`、watchdog 回调与 `shutdown()` **严禁获取 `self._upgrade_lock`**，已对照 `lease_watchdog.py` 实码核验零死锁）：
     - `POST /v1/self-upgrade` 在 `self._upgrade_lock` 内按严格顺序执行：**第一步**优先比对 `state.json.upgrade_id == req.upgrade_id`（命中即刻幂等返回 `202` 与当前状态，无论活跃中间态还是终态，优先于 `.upgrade.lock` 检查以避免网络超时重试时误返 `409`）；**第二步**校验 `.upgrade.lock` 未被占用且 `state.json` 非活跃中间态（不同 `upgrade_id` 返回 `409 UPGRADE_IN_PROGRESS`）；**第三步**校验 `active_leases()` 与 `running_jobs` 为空，随后立即置位 `_upgrade_in_progress = True`、**同步原子写入（`tempfile + os.replace`）初始 `state.json`（含新 `upgrade_id`、`from_version`、`target_version`、`status: "downloading"`、`started_at`）并更新内存态**，再释放锁、拉起后台异步任务并返回 `202 Accepted`（彻底消除返回 `202` 至异步落盘之间的幂等重试误返 `409` 与状态观测旧值竞态）；
     - `acquire_lease()` 与 `start_local_bench()` 在 `self._upgrade_lock` 内检查 `_upgrade_in_progress` 或 `.upgrade.lock`（升级进行中直接拒绝返回 `409 UPGRADE_IN_PROGRESS`），且 `start_local_bench()` 在持 `self._upgrade_lock` 期间完成 `self._jobs[job_id] = {"status": "running", ...}` 注册；
     - 异步下载校验完毕、拉起 `run-upgrade.sh` 前在 `self._upgrade_lock` 内二次复核 `active_leases()` 与 `running_jobs` 为空；若非空，清除 `_upgrade_in_progress` 并写入 `state.json`（`status="failed", error_code="AGENT_BUSY"`），由控制面按 `busy_policy` 与同步 `409 AGENT_BUSY` 一致处理。
   - **启动全中间态崩溃对账防死锁**：`NodeAgentService` 初始化启动时，若 `.upgrade.lock` 未被任何存活进程持有：
     - 若 `state.json.status == "downloading"` → 自动收敛为 `status="failed", error_code="AGENT_RESTARTED_DURING_DOWNLOAD"`；
     - 若 `state.json.status == "installing"` → 比对当前 `__version__ == state.target_version`，一致则收敛为 `status="succeeded"`，不一致则收敛为 `status="failed", error_code="AGENT_RESTARTED_DURING_INSTALL"`。
3. **双托管模式运行身份与写权限预检矩阵**：
   - `systemd` 模式：默认以 root 运行（或具备完整目标路径写权限 + 免密 `systemctl`/`systemd-run` 权限），预检 `INSTALL_ROOT`、`ENV_DIR`、`BIN_DIR`、`UNIT_FILE`、`WORK_ROOT` 写权限及 `systemd-run --version` 可调用性；不满足返回 `403 UPGRADE_PRIVILEGE_DENIED`；
   - `process` 模式：预检当前进程用户对 `INSTALL_ROOT`、`ENV_DIR`、`RUN_DIR`、`WORK_ROOT` 的写权限；不满足返回 `403 UPGRADE_PRIVILEGE_DENIED`。
4. **双目录精确磁盘空间预检公式**：
   - 设请求入参 `size_bytes` 对应的压缩体积为 $S$（未传或 `<= 0` 时默认按 `512 MiB` 计）：
     - 若 `WORK_ROOT` 与 `INSTALL_ROOT` 位于同一文件系统（`os.stat().st_dev` 相同）：可用空间须 $\ge \max(2048\text{ MiB},\ 3.5 \times S)$；
     - 若位于不同文件系统：`WORK_ROOT` 可用空间须 $\ge \max(1024\text{ MiB},\ 1.5 \times S)$，且 `INSTALL_ROOT` 可用空间须 $\ge \max(2048\text{ MiB},\ 2.5 \times S)$；
   - 不足立即返回 `507 INSUFFICIENT_DISK_SPACE`。
5. **版本策略与异步完整性校验**：
   - SemVer 2.0.0 比较在同步预检阶段执行，默认拒绝降级（`allow_downgrade=false` 同步返回 `422 DOWNGRADE_NOT_ALLOWED`，显式 `true` 时允许管理员受控回退）；
   - 下载完成后在异步任务中校验整包 `sha256 == expected_sha256` 及 `kit_manifest.json`（`arch == host_arch`、`role in ("agent", "all")`、`self_contained == true`、`inferbench_version == target_version`），失败时释放 `_upgrade_in_progress` 并将 `status="failed"`、`error_code="PACKAGE_INTEGRITY_FAILED"` 写入 `state.json`。

#### 4.2.3 租约保护、CAS 排空锁、无死锁金丝雀与状态机
1. **节点分类（`GET /v1/nodes/upgrade-plan`）**：
   - `up_to_date`：`agent_version == target_version`（默认不勾选）；
   - `ahead`：`agent_version > target_version`（版本超前，默认不勾选，仅允许显式 `allow_downgrade=true` 选中）；
   - `co_located`：`is_control_host == true`（同宿控制面节点，已随 `install-inferbench.sh` 原子升级，不可纳入独立 OTA）；
   - `eligible`：`online`、非同宿、版本落后且目标架构存在匹配 canonical 包（默认勾选）；
   - `offline`：节点离线，不可纳入本批次 OTA（提示恢复上线后重试或使用既有单机 SSH 部署）；
   - `blocked`：目标架构缺少与目标版本匹配的完整 canonical Agent 包。
2. **租约冲突策略（`busy_policy`）与条件 CAS 排空锁**：
   - `skip`（默认）：跳过当前持有活跃租约或运行中压测的节点（标记 `skipped`）；
   - `drain_wait`：通过条件 CAS 方法 `acquire_node_draining_rollout(node_id, rollout_id)`（`WHERE node_id = ? AND draining_rollout_id = ''`）将节点置为 `draining`（`PlanExperimentUseCase` / `confirm_experiment_async` 拒绝对其分配新实验并返回 `409 NodeDrainingError`），等待活跃租约自然释放（默认超时 `drain_timeout_sec=1800`）。超时后转入 `skipped`（`phase_message="drain_timeout_node_still_busy"`），**不计入 `failure_threshold` 熔断计数**。
   - **终态必释放保证**：无论节点任务正常进入 `succeeded` 还是进入 `rolled_back` / `skipped` / `failed` / `cancelled`，均在统一终态钩子中调用 `release_node_draining_rollout(node_id, rollout_id)`（`WHERE node_id = ? AND draining_rollout_id = ?`）释放排空锁。
   - **硬红线**：无强抢租约开关；若 Agent 返回同步 `409 AGENT_BUSY` 或异步 `state.json.error_code == "AGENT_BUSY"`，控制面在 `skip` 下转 `skipped`，在 `drain_wait` 下保持 `draining` 退避重试直至超时。
3. **滚动策略与无死锁状态机契约**：
   - **金丝雀优先（`canary_first: true`）**：第 0 批仅升级 1 台节点：
     - 若金丝雀节点进入 `succeeded`，放开后续并发批次；
     - 若金丝雀节点进入 `skipped`，**自动顺延下一台 `pending` 节点接任金丝雀**（若已无剩余 `pending` 节点，批次直接收尾转 `completed`）；
     - 若金丝雀节点进入 `failed` 或 `rolled_back`，**无论 `failure_threshold` 设为何值，立即熔断转 `paused`**（`phase_message="canary_failed"`），绝不出现 `running` 死锁；
   - **受控并发（`max_concurrency`，默认 `2`，范围 `1..8`）**：限制同时下载与重启的节点数；
   - **失败熔断（`failure_threshold`，默认 `1`）**：仅统计 `failed` + `rolled_back` 节点数（**不计入 `skipped`**），且**仅在 `upgrade_rollouts.status == 'running'` 时生效**（严禁覆盖 `cancelling`），达到阈值后自动转为 `paused` 停止派发新节点；
   - **终态判定**：所有节点任务进入终态后，若 rollout 处于 `cancelling` → 终态 `cancelled`；否则若存在任一 `failed` 或 `rolled_back` → `partial_failed`；否则（全部为 `succeeded` 和/或 `skipped`）→ `completed`；
   - **干预动作语义**（非法状态转移统一返回 `409 INVALID_ROLLOUT_STATE`）：
     - `pause`：`running` → `paused`，停止新派发但不中断在途安装；
     - `resume`：`paused` → `running`，继续调度剩余 `pending` 任务；若此前因 `canary_failed` 暂停且尚无任一金丝雀节点进入 `succeeded`，`resume` 保持单节点金丝雀模式并顺延下一台 `pending` 节点接任金丝雀，同时将已确认暂停的失败计数基线前移（仅后续新增 `failed`/`rolled_back` 达到 `failure_threshold` 时再次熔断）；
     - `cancel`：`running` / `paused` → 立即持久化为 `cancelling`，将剩余 `pending` / `draining` 任务标为 `cancelled` 并立即释放其 `draining_rollout_id`；待所有在途安装收敛后自动转为 `cancelled`（控制面重启时保持取消收敛语义，绝不恢复派发）；
     - `retry-failed`：仅允许在 `paused` / `partial_failed` / `completed`（存在 `skipped` 时）执行，将 `failed` / `rolled_back` / `skipped` 任务重置为 `pending`、**轮换生成全新 `upgrade_id` 并递增 `attempt_count`**（失败计数按当前任务态动态计算），将 rollout 恢复为 `running`。

### 4.3 接口契约与数据模型

#### 4.3.1 Control Plane 新增端点与既有路由兼容
在 `inferbench/interfaces/control_api/app.py` 中新增专用依赖 `_verify_cluster_token`（`cluster_token_dependency = [Depends(_verify_cluster_token)]`，常量时间比对原始集群 Token，拒绝普通个人 Token），并将 `GET /v1/system/upgrade-readiness` 内联注册在 `control_api/app.py`（紧邻 `/v1/health`）。对于 Agent 包下载，**直接扩展 `control_api/app.py:188-218` 既有的 `@app.get("/v1/nodes/agent-packages/{package_ref}/download")` 端点**（严禁另起同路径 Router 造成 FastAPI 路由遮蔽）：`service.resolve_agent_package_download(package_ref)` 同时支持 16 位十六进制 `package_id` 与合法 `filename`，直接复用 `.package_index.json` 缓存的 `sha256` 与 `inferbench_version`（避免每次下载重读整包重算哈希）；鉴权保持同时兼容 `X-Enrollment-Code`、全局集群令牌与 **per-node bound token（`service.authenticate_node_token(cand)`）**，确保经注册码接入的节点可正常执行 OTA 下载；`X-Protocol-Version` 为可选头（保障注册码下载向后兼容），提供时校验协议主版本兼容（不兼容返回 `422`）；同时补充返回 `X-InferBench-Version` 响应头并复用 `FileResponse` 原生分块与 `Range` 支持。控制面出站调节点 `/v1/self-upgrade*` 复用 `http_node_client.py` 既有 `token_resolver`（自动取节点专属 `node_token`，缺省回退全局集群令牌），并更新 `http_node_client.py._request_json()` 优先解析 Node Agent 返回的扁平 `ErrorEnvelope` JSON（保留原始 `code`/`message`/`retryable`/`hint` 而非覆写为 `AGENT_HTTP_{code}`）。下表中 `X-Actor` 均为可选头（沿用既有 `routes_nodes.py` 约定，缺省按 `human` 处理）；其余管理端点挂载在 `routes_nodes.py`：

| 方法与路径 | 鉴权依赖 | 说明 |
|---|---|---|
| `GET /v1/system/upgrade-readiness` | `cluster_token_dependency`（`control_api/app.py` 内联） | 供 `install-control.sh` 门禁检查在途实验、活跃 rollout、部署与异步导出 |
| `GET /v1/system/installer-packages` | `admin_dependencies` | 列出已上传的 All-in-One 平台升级包（`inferbench-installer-<arch>-<version>-<date>.tar.gz`）及校验摘要，与节点部署用 `GET /v1/nodes/agent-packages` 严格隔离 |
| `POST /v1/system/installer-packages/upload` | `admin_dependencies` + 可选 `X-Actor` | **平台升级专用上传入口（流式分块落盘）**：严禁 `await request.body()` 整包读入内存（防 `MemoryMax=4G` OOM），仅接受 `inferbench-installer-<arch>-<version>-<date>.tar.gz`，边写磁盘边计算 SHA-256 与体积上限校验（超限返 `413`），校验宿主机架构、版本、`kit_manifest.json` 与内嵌双架构 Agent 包；同步更新既有 `routes_nodes.py:103-123`，在 **`await request.body()` 之前**先校验文件名，命中 `inferbench-installer-*.tar.gz` 直接返回 HTTP `422`（杜绝误传大包 OOM，同时在 `save_agent_package()` 保留防御性校验） |
| `POST /v1/system/platform-upgrade` | `admin_dependencies` + 可选 `X-Actor` | 发起 All-in-One 平台升级（`202 Accepted`）：先获取 `.platform-upgrade.lock` 并发锁（占用返 `409 PLATFORM_UPGRADE_IN_PROGRESS`）再完成写权限/磁盘/SemVer 降级与 `upgrade-readiness` 门禁校验（任一预检失败立即释放锁），随后在脱离控制面 cgroup/session 的独立升级器（`systemd-run` / `process` + Python `fcntl.flock(O_CLOEXEC)`）中执行 `install-inferbench.sh`，并将状态与 `auto_upgrade_agents` 意图持久化至 `${STATE_DIR}/upgrades/platform-state.json` |
| `POST /v1/system/platform-upgrade/finalize` | `cluster_token_dependency`（内部回调） | 脱离升级器在完成控制面 + 同宿 Agent 验收并原子写入 `platform-state.json`（`status="succeeded"`）后回调，在控制面已就绪态下按 `ota_idempotency_key` 幂等触发在线 Agent OTA 批次 |
| `GET /v1/system/platform-upgrade/status` | `admin_dependencies` | 读取 `${STATE_DIR}/upgrades/platform-state.json`，供统一进度面板在控制面重启后重连恢复，展示「控制面升级 → 同宿 Agent 升级 → 关联节点 OTA 批次（`rollout_id`）」全链路状态 |
| `GET /v1/nodes/agent-packages/{package_ref}/download` | `app.py:188-218` 统一鉴权（`X-Enrollment-Code` / 全局集群令牌 / `node_token`） | 扩展现有 `FileResponse` 下载端点同时支持 `package_id` 与 `filename`（复用索引缓存 SHA-256，支持 `Range`，返回 `X-Package-SHA256`、`X-InferBench-Version`、`Content-Length`）；可选 `X-Protocol-Version` 携带时校验主版本兼容（不兼容返 `422`） |
| `GET /v1/nodes/upgrade-plan` | `admin_dependencies` | 扫描全集群版本漂移（支持可选 `?target_version=`，默认控制面 `__version__`），返回目标包摘要与节点分类（`up_to_date` / `ahead` / `eligible` / `co_located` / `offline` / `blocked`）、`busy` 状态及匹配 `package_id` |
| `POST /v1/nodes/upgrade-rollouts` | `admin_dependencies` + 可选 `X-Actor` | 创建并异步启动批量升级批次（新建返回 `202 Accepted`）；若 `.platform-upgrade.lock` 被占用或 `platform-state.json` 处于活跃中间态，拒绝外部请求并返回 `409 PLATFORM_UPGRADE_IN_PROGRESS`（仅豁免内部 `auto_upgrade_agents` 触发）；要求 `Idempotency-Key`（同 key + 同规范化 payload 返回 `200` 原 `rollout_id`，同 key + 不同 payload 返回 `409 IDEMPOTENCY_CONFLICT`）；目标节点已被活跃 rollout 占用返回 `409 NODE_UPGRADE_IN_PROGRESS`；支持参数：`node_ids`（或 `all_outdated: true`）、`target_version`（可选，默认控制面版本）、`canary_first`、`max_concurrency`、`busy_policy`、`drain_timeout_sec`、`failure_threshold`、`allow_downgrade` |
| `GET /v1/nodes/upgrade-rollouts` | `admin_dependencies` | 分页列出最近升级批次 |
| `GET /v1/nodes/upgrade-rollouts/{rollout_id}` | `admin_dependencies` | 获取指定批次总览及每台节点阶段、尝试次数、耗时、前后版本、是否回滚与脱敏日志尾部 |
| `POST /v1/nodes/upgrade-rollouts/{rollout_id}/{action}` | `admin_dependencies` + `X-Actor` | 控制批次：`action` ∈ `{pause, resume, cancel, retry-failed}`，非法转移返回 `409 INVALID_ROLLOUT_STATE` |

#### 4.3.1.1 平台升级（All-in-One）接口契约与 `platform-state.json` Schema
- **标识与文件名校验**：`package_id` 必须匹配 `^[a-f0-9]{16}$`（取归档 `sha256[:16]`）；上传文件名必须匹配 `^inferbench-installer-(x86_64|aarch64)-[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?-\d{8}(\d{6})?\.tar\.gz$`，不合法返回 `422 INVALID_IDENTIFIER`。
- **流式上传、前置预检与并发保护**：`POST /v1/system/installer-packages/upload` 强制按 `1 MiB` 分块流式写入临时文件并同步计算 SHA-256 与体积上限检查（默认上限 `4 GiB`，超限立即删除临时文件并返回 `413 PAYLOAD_TOO_LARGE`，杜绝 `await request.body()` 整包入内存导致 `MemoryMax=4G` OOM），校验通过后原子 `os.replace` 落盘；`POST /v1/system/platform-upgrade`（支持 `package_id`、`auto_upgrade_agents`、`allow_downgrade: false`、`force_restart_running: false`）按防 TOCTOU 顺序依次校验：① **先校验/获取** `${STATE_DIR}/upgrades/.platform-upgrade.lock`（占用返 `409 PLATFORM_UPGRADE_IN_PROGRESS`；后续任一预检失败立即释放锁）；② SemVer 降级门禁（默认拒降返 `422 DOWNGRADE_NOT_ALLOWED`）；③ 控制面运行目录写权限及 `systemd-run`/非 root 权限（不足返 `403 UPGRADE_PRIVILEGE_DENIED`）；④ `INSTALL_ROOT` 与 `STATE_DIR` 双目录磁盘余量（不足返 `507 INSUFFICIENT_DISK_SPACE`）；⑤ `upgrade-readiness` 门禁（未就绪且 `force_restart_running=false` 时返 `409 PLATFORM_NOT_READY`）。通过后读取 `control.env` 持久化的 `INFERBENCH_INSTALL_ROOT`/`INFERBENCH_ENV_DIR`/`INFERBENCH_SERVICE_MANAGER`，拉起脱离控制面 cgroup/session 的独立升级器（`systemd-run` 或 `start_new_session=True` + Python `fcntl.flock(O_CLOEXEC)` 包装器），原样透传实例路径及（必要时的）`--allow-non-root` / `--force-restart-running` 执行 `install-inferbench.sh`。
- **`platform-state.json` 统一 Schema**：
  ```json
  {
    "upgrade_id": "pupg_0123456789ab",
    "package_id": "a1b2c3d4e5f67890",
    "from_version": "1.6.0",
    "target_version": "1.6.1",
    "status": "idle",
    "error_code": "",
    "rolled_back": false,
    "auto_upgrade_agents": true,
    "ota_idempotency_key": "platform-pupg_0123456789ab-ota",
    "rollout_id": "",
    "started_at": "2026-12-24T06:00:00Z",
    "finished_at": null,
    "output_tail": ""
  }
  ```
  - `status` 枚举：`idle` | `pending` | `upgrading_control` | `upgrading_agent` | `verifying` | `succeeded` | `rolled_back` | `failed`；`output_tail` 与 Agent `state.json` 同口径执行 `<= 4096` 字节截断及密钥/Token 脱敏。
- **崩溃自愈对账与双路径幂等触发在线 Agent OTA（消除 All-in-One 重启时序死触发）**：
  1. **启动崩溃自愈对账（`cli/main.py` `_cmd_serve_control()`）**：紧随 `svc.reconcile_orphaned_upgrade_rollouts()` 读取 `platform-state.json`；若 `status` 停留在活跃中间态（`pending` / `upgrading_control` / `upgrading_agent` / `verifying`）且 `.platform-upgrade.lock` 未被存活进程持有，比对当前 `__version__ == target_version`——一致则收敛为 `status="succeeded"`，否则收敛为 `status="failed"`、`error_code="PLATFORM_UPGRADE_INTERRUPTED"`，避免 UI 进度面板永久卡死；
  2. **就绪后自动触发在线 Agent OTA（双路径幂等收敛）**：因 All-in-One 模式下新控制面在 Step 4 重启时同宿 Agent 尚未完成升级（`platform-state.json` 仍处中间态），且 `_cmd_serve_control()` 早于 `uvicorn` 监听与 `fleet_observer.start()`，故严禁在 `_cmd_serve_control()` 内直接发 OTA；改为：① **主路径**：脱离升级器在完成控制面 + 同宿 Agent 验收并原子写入 `platform-state.json`（`status="succeeded"`）后，回调新控制面 `POST /v1/system/platform-upgrade/finalize`（挂 `cluster_token_dependency`）；② **兜底路径**：FastAPI `_lifespan`（`control_api/app.py:45-53`）在 `service.fleet_observer.start()` 且监听就绪后，等待首个心跳宽限窗（如 `5s`）运行一次性可取消后台检查。两条路径均**仅当** `status == "succeeded"`、`auto_upgrade_agents == true`、`rollout_id == ""` 且 `target_version == __version__` 时触发（失败或回滚绝不触发；无符合条件在线节点时跳过并记录日志），共享持久化的 `ota_idempotency_key` 幂等创建在线 Agent OTA 批次并将返回的 `rollout_id` 原子写回 `platform-state.json`。

#### 4.3.2 Node Agent 新增白名单端点、CLI/Registrar 接线、`state.json` 与标准错误信封
- **CLI 与依赖注入接线（`cli/main.py`、`agent_api/app.py`、`registrar.py`）**：
  - `inferbench/interfaces/cli/main.py`：`build_parser()` 的 `agent` 子命令补齐 `--install-root`（`INFERBENCH_INSTALL_ROOT`）、`--env-dir`（`INFERBENCH_ENV_DIR`）、`--service-manager`（`INFERBENCH_SERVICE_MANAGER`）、`--is-control-host`（`INFERBENCH_IS_CONTROL_HOST`）参数绑定；`_cmd_serve_agent()` 将 `control_url`、`install_root`、`env_dir`、`service_manager`、`is_control_host` 注入 `NodeAgentService(...)`（`inferbench/interfaces/agent_api/app.py`，复用已有工作目录属性 `self._work_root`）；
  - `NodeAgentService.capabilities()` 与 `registrar.py`：由 `NodeAgentService.capabilities()` 统一输出 `service_manager`、`install_root`、`is_control_host` 与 `co_located`（`bool(self._is_control_host)`，保证纯 CLI 参数与环境变量双路径单一事实源），`registrar.py` 的 `build_register_payload()` 优先消费 `capabilities()` 结果上报；`ControlPlaneRegistrar.__init__()` 新增可选 `upgrade_status_fn`，并在 `cli/main.py` 的 `_cmd_serve_agent()` 构造 `ControlPlaneRegistrar(...)` 时通过构造注入传入 `upgrade_status_fn=svc.get_upgrade_summary`（与既有 `capabilities_fn` / `topology_fn` 等回调保持同一注入点）；`heartbeat_once()` 在 `status != "idle"` 时附带 `last_upgrade` 摘要（`status == "idle"` 时省略）。
- **专用强鉴权依赖**：在 `agent_api/app.py` 新增独立 FastAPI 依赖 `_auth_strict_protocol`（`x_protocol_version: str = Header(...)` 无默认值，缺失即拒绝），专供 `/v1/self-upgrade*` 路由挂载，不复用带默认值的 `_auth`。
- **端点**：
  - `POST /v1/self-upgrade`：同步预检通过后，在 `self._upgrade_lock` 临界区内同步置位 `_upgrade_in_progress = True` 并原子落盘初始 `state.json`（`status: "downloading"`），随后释放锁、异步拉起下载与脱离升级，返回 `202 Accepted` 及 `{upgrade_id, status: "accepted"}`；
  - `GET /v1/self-upgrade/status`：返回 `${self._work_root}/upgrades/state.json`；从未升级过时返回 `200 {"status": "idle"}`。
- **`state.json` / `/v1/self-upgrade/status` / 心跳 `last_upgrade` 统一 Schema**：
  ```json
  {
    "upgrade_id": "upg_0123456789ab",
    "from_version": "1.6.0",
    "target_version": "1.6.1",
    "status": "downloading",
    "error_code": "",
    "rolled_back": false,
    "started_at": "2026-12-24T06:00:00Z",
    "finished_at": null,
    "output_tail": ""
  }
  ```
  - `status` 枚举：`idle` | `downloading` | `installing` | `succeeded` | `rolled_back` | `failed`；
  - 心跳 `last_upgrade` 携带同构摘要对象（省略 `output_tail`）。
- **标准扁平 `ErrorEnvelope` 与错误码目录**：
  - 同步预检失败直接复用仓库 `domain/models.py:87-112` 既有 `ErrorEnvelope(layer=ErrorLayer.NODE_AGENT, code=..., message=..., retryable=..., hint=...).to_dict()` 通过 `JSONResponse` 返回标准扁平 JSON（与 `agent_api/app.py:714-719` 一致，控制面统一读取 `body["code"]`）；
  - **同步预检 HTTP 错误码**：`403 UPGRADE_PRIVILEGE_DENIED`、`409 AGENT_BUSY`、`409 UPGRADE_IN_PROGRESS`、`409 CO_LOCATED_CONTROL_HOST`、`422 INVALID_IDENTIFIER`、`422 DOWNGRADE_NOT_ALLOWED`、`507 INSUFFICIENT_DISK_SPACE`；
  - **异步执行失败码（`state.json.error_code`）**：`PACKAGE_INTEGRITY_FAILED`、`DOWNLOAD_FAILED`、`AGENT_BUSY`、`AGENT_RESTARTED_DURING_DOWNLOAD`、`AGENT_RESTARTED_DURING_INSTALL`、`INSTALL_FAILED`。

#### 4.3.3 SQLite Schema 迁移、领域模型序列化与全中间态重启收敛
新增 `inferbench/adapters/storage/migrations/006_upgrade_rollouts.sql`，并在 `SqliteExperimentRepo._init_schema()`（`inferbench/adapters/storage/sqlite_repo.py`）中显式注册 `_MIGRATION_006`；通过 `_ensure_column("nodes", "draining_rollout_id", "TEXT NOT NULL DEFAULT ''")` 扩充 `nodes` 表，并同步更新 `inferbench/domain/models.py`：
- `Node` dataclass 新增 `draining_rollout_id: str = ""`，同步更新手动字面量 `Node.to_dict()` 输出 `draining_rollout_id`；
- `NodeCapabilities` 新增 `service_manager: str = ""`、`install_root: str = ""`、`is_control_host: bool = False`、`co_located: bool = False`、`roles: tuple[str, ...] = ()`，在 `NodeCapabilities.from_dict()` 中使用安全布尔解析函数（正确处理 `"false"` / `"0"` / `False` / `None`，禁用朴素 `bool(val)`）；
- `_row_to_node()` 读取 `draining_rollout_id`；**`upsert_node()` 防心跳覆盖**：`ON CONFLICT(node_id) DO UPDATE SET` 子句**严禁覆盖 `draining_rollout_id`**，排空态仅由 CAS 方法 `acquire_node_draining_rollout(node_id, rollout_id)` 与 `release_node_draining_rollout(node_id, rollout_id)` 原子更新。

```sql
CREATE TABLE IF NOT EXISTS upgrade_rollouts (
    rollout_id TEXT PRIMARY KEY,
    idempotency_key TEXT UNIQUE,
    request_hash TEXT NOT NULL DEFAULT '',
    target_version TEXT NOT NULL,
    status TEXT NOT NULL,           -- running | paused | cancelling | completed | partial_failed | cancelled
    canary_first INTEGER NOT NULL DEFAULT 1,
    max_concurrency INTEGER NOT NULL DEFAULT 2,
    busy_policy TEXT NOT NULL DEFAULT 'skip',
    drain_timeout_sec INTEGER NOT NULL DEFAULT 1800,
    failure_threshold INTEGER NOT NULL DEFAULT 1,
    allow_downgrade INTEGER NOT NULL DEFAULT 0,
    actor_name TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    summary_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS upgrade_node_tasks (
    task_id TEXT PRIMARY KEY,
    rollout_id TEXT NOT NULL REFERENCES upgrade_rollouts(rollout_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    upgrade_id TEXT NOT NULL DEFAULT '',  -- 单次尝试 ID（^upg_[a-z0-9]{12,32}$），每次 retry-failed 轮换
    attempt_count INTEGER NOT NULL DEFAULT 0,
    arch TEXT NOT NULL,
    from_version TEXT NOT NULL DEFAULT '',
    to_version TEXT NOT NULL,
    package_name TEXT NOT NULL DEFAULT '',
    package_sha256 TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,           -- pending | draining | downloading | installing | verifying | succeeded | rolled_back | skipped | failed | cancelled
    phase_message TEXT NOT NULL DEFAULT '',
    rolled_back INTEGER NOT NULL DEFAULT 0,
    output_tail TEXT NOT NULL DEFAULT '',
    started_at TEXT,
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE(rollout_id, node_id)
);

CREATE INDEX IF NOT EXISTS idx_upgrade_node_tasks_rollout
    ON upgrade_node_tasks(rollout_id, status);
```

- **控制面重启全中间态收敛**（在 `inferbench/interfaces/cli/main.py` 的 `_cmd_serve_control()` 启动路径紧随 `reconcile_orphaned_jobs()` 与 `reconcile_orphaned_exports()` 调用 `svc.reconcile_orphaned_upgrade_rollouts()`）：
  - `draining`：调用 `release_node_draining_rollout(node_id, rollout_id)` 解除排空，标为 `failed`（`phase_message="control_restarted_during_drain"`，支持 `retry-failed`）；
  - `downloading`：主动探测 Agent `GET /v1/self-upgrade/status`，比对 `status.upgrade_id == task.upgrade_id`（无匹配标 `failed`，有匹配按真实状态续接）；
  - `installing` / `verifying`：主动探测 Agent `/v1/health`（`ok is True` + `agent_version`）与 `/v1/self-upgrade/status` 收敛真实终态（`succeeded` / `rolled_back` / `failed`），并在统一终态钩子中释放 `draining_rollout_id`；
  - `cancelling` 批次：重启后保持 `cancelling`，待剩余在途任务全部收敛后标为 `cancelled`。
- **SSE 事件流**：新增 `upgrade_rollout_started`、`upgrade_node_updated`、`upgrade_rollout_paused`、`upgrade_rollout_completed` 复用现有 `EventHub`。

### 4.4 Web UI、CLI 与 Agent Skills 交互旅程

#### Web UI（`inferbench/interfaces/web_ui/` & `inferbench/interfaces/control_api/app.py`）
为遵循受控前端文件 `<= 800` LOC 规范，新增独立模块 `app-upgrade.js`，在 `app-nodes.js` 中仅做轻量挂载：
1. **静态资源防缓存错配**：在 `inferbench/interfaces/control_api/app.py` 的 `app.mount("/")` 之前注册显式 `GET /` 与 `GET /index.html` 路由，读取 `index.html` 并对本地 `./` 静态 `.js`/`.css`/`.svg` 的 `href`/`src` 引用执行**正则改写**：已有 `v=<existing>` 时改写为 `?v=<__version__>-<existing>`（保留同版本内单文件热修修订号），无 `?v=` 时追加 `?v=<__version__>`，严禁产生双 `?v=`，且**该显式路由响应本身必须显式设置 `Cache-Control: no-cache` 响应头**（避免绕过 `_RevalidatingStaticFiles` 导致旧版 `index.html` 被缓存）。
2. **顶部版本漂移横幅**：检测到任一 `eligible` 节点时，在「节点管理」顶部展示汇总条（如 `控制面 v1.6.1 · 6/8 台节点可一键升级`）与主按钮 **「一键批量更新 Agent」**。
3. **节点卡片状态徽标**：版本落后节点展示 `v1.6.0 → 可升 v1.6.1` 徽标与单节点一键「更新 Agent」按钮；同宿节点标记「随控制面同步」；排空中节点展示「升级排空中」徽标；超前节点标记「版本超前」。
4. **两阶段免 SSH 确认弹窗**：
   - **确认页**：自动列出双架构匹配的目标包（版本 + SHA-256 前 12 位）；按「可一键 OTA」「当前实验中」「离线/阻塞」「同宿随控制面同步」分组展示（无任何 SSH 密码输入框）；默认勾选「金丝雀优先（先升 1 台）+ 并发 2 + 遇错暂停 + 跳过忙节点」。
   - **进度看板**：按 SSE 实时刷新各节点阶段进度、尝试次数、版本号与脱敏日志，提供「暂停」「继续」「重试失败节点」「取消」操作。
5. **独立「平台升级」面板（仅管理员可见，与节点部署上传严格隔离）**：
   - 在「算力节点」页面顶部新增独立的 **「平台升级」** 入口（与既有「上传安装包」入口完全分离；现有入口严格保留仅用于 `inferbench-agent-*.tar.gz` 节点部署，误传 `inferbench-installer-*.tar.gz` 直接拒收）。
   - 面板展示当前控制面版本与已上传的 All-in-One 升级包，提供专用上传入口（仅接受 `inferbench-installer-<arch>-<version>-<date>.tar.gz`），上传后自动校验架构、版本、SHA-256、`kit_manifest.json` 及内嵌双架构 Agent 包。
   - 管理员二次确认后，由脱离控制面 cgroup/session 的独立升级器按序执行：① 升级控制面 → ② 升级同宿 Agent → ③ 重启就绪后自动以持久化幂等键创建全部符合条件的在线 Agent OTA 批次。
   - **统一进度面板**：通过轮询 `GET /v1/system/platform-upgrade/status`（跨越控制面重启窗口自动重连）与节点 OTA SSE 合并展示「控制面升级 + 同宿 Agent + 节点 OTA」全链路状态。
   - **演进说明**：当前信息架构下放置在「算力节点」页顶部为最小合理落点；后续若新增全局「系统管理」页面，可零改动将「平台升级」面板整体迁移至全局系统入口。

#### CLI 与 Agent-First 闭环
为严守 `cmd_api.py <= 800` LOC（当前 624 行）与 `main.py <= 800` LOC（当前 670 行），新增独立命令模块 `inferbench/interfaces/cli/cmd_api_upgrade.py`，在 `cmd_api.py` 轻量注册；当本地 CLI 检测到远端控制面 `/v1/health.version` 与本地版本不一致时，仅向 `stderr` 输出一行非阻断升级提示（不影响 `stdout` JSON）：

```bash
# 查看全集群版本漂移与升级计划（只读）
inferbench api upgrade-plan

# 发起全量可升级节点一键批量 OTA（金丝雀 + 并发 2 + 跳过忙节点）
inferbench api upgrade-agents --all-outdated --canary-first --max-concurrency 2

# 轮询升级批次（单次 --wait 严格 <= 95s，遵守防黑洞红线）
inferbench api get-upgrade-rollout --rollout-id upg_xxx --wait

# 批次干预：pause / resume / cancel / retry-failed
inferbench api upgrade-rollout-action --rollout-id upg_xxx --action retry-failed
```

## 5. 分阶段可落地实施计划与验收门禁

严格遵循 Clean Architecture 四层单向依赖（`domain` ← `ports` ← `application` ← `adapters` / `interfaces`）与 `AGENTS.md` §4 强制变更同步矩阵，拆分为 3 个独立可评审的 PR 逐步落地（注：Phase 2 新增的 Control API 路由与 Phase 3 的 CLI/Skills 契约同步在发布前紧邻合入，且每阶段均保持 `test_agent_skills_sync.py` 全绿）：

### Phase 1：存量原地升级无卡点 + 安装包元数据治理
- **核心改动**：
  - `inferbench/adapters/packaging/offline_kit_builder.py`：`kit_manifest.json` 保留 `built_at` 并新增 `inferbench_version` / `protocol_version`，`build()` 产物归档纳入版本号，`_inspect_agent_archive()` 强制核对版本一致，补齐 `CONTROL_PLANE_REQUIRED_PATHS`（含 `005` 迁移），更新 `render_role_quickstart()`（Lines 684, 802）迁移范围文案。
  - `inferbench/adapters/transport/ssh_deployer.py`：引入 `.package_index.json` 原子缓存（只读降级）与 SemVer 2.0.0 排序（仅索引 canonical `.tar.gz` 且保留全部既有返回键），`resolve_agent_package()` 严格架构匹配并修正缺包提示，单机 SSH 安装后自动清理远端临时包。
  - `inferbench/interfaces/control_api/app.py`：新增专用集群令牌鉴权依赖 `_verify_cluster_token`（`cluster_token_dependency`，常量时间比对原始集群 Token，拒绝普通个人 Token），并紧邻 `/v1/health` 内联注册 `GET /v1/system/upgrade-readiness`。
  - `deploy/install-inferbench.sh`、`deploy/install-control.sh`、`deploy/bootstrap-agent.sh`、`deploy/inferbench-service.sh`、`deploy/systemd/inferbench-control.service.tmpl`、`deploy/systemd/inferbench-agent.service.tmpl`：
    - `install-inferbench.sh` 全参数 `*_EXPLICIT` 防覆盖、存量纯 `agent` 模式放行、安全纯 Bash `.env` 预读、All-in-One `${STATE_DIR}/backups/` `0600` handoff 文件与 `--defer-finalize`/`--finalize-handoff`/`--rollback-handoff` 协同原子回滚；
    - `install-control.sh` & `inferbench-control.service.tmpl`：`inferbench-control.service.tmpl:13` 改为 `EnvironmentFile=-__ENV_FILE__` 且同步更新 `install-control.sh:847` 替换键为 `"__ENV_FILE__"`；在 `control.env` 持久化 `INFERBENCH_INSTALL_ROOT`/`INFERBENCH_ENV_DIR`/`INFERBENCH_SERVICE_MANAGER`；安全纯 Bash 前置读取 `control.env` 并捕获 `OLD_CONTROL_PORT`/`OLD_CLUSTER_TOKEN`、`ROLLBACK_ARMED` 配合 `BACKUP_COMPLETE`/`CURRENT_SWITCHED` 分阶段守卫接入 `EXIT` trap、五步停服静态热备（`umask 077`/`chmod 700`、含 `users.json`、存在时的 `node_tokens.json` + `HAD_NODE_TOKENS`、全量配置快照及存在时的 `agent.env` + `HAD_AGENT_ENV`、迁出 `/tmp` 且移除 `EXIT` trap 误删 `BACKUP_DIR`）、延迟播种与版本号防同日覆盖命名、双目录 `df` 预检、控制面看门狗（`status=="ok"` + `version`）、回滚 `systemctl reset-failed`、清理保护 `PREV_TARGET`、移除冗余拷贝 `kits/`；
    - `bootstrap-agent.sh` & `inferbench-agent.service.tmpl`：`inferbench-agent.service.tmpl:21` 改为 `EnvironmentFile=-__ENV_FILE__` 且同步更新 `bootstrap-agent.sh:563-573`（将 `("__ENV_FILE__", env_file)` 加入替换表并移除第 573 行）、持久化 `INFERBENCH_INSTALL_ROOT`/`INFERBENCH_ENV_DIR`/`INFERBENCH_SERVICE_MANAGER`、`*_EXPLICIT` 标记、`BACKUP_DIR` 迁出 `/tmp` 至 `${INSTALL_ROOT}/.upgrade-backup/`（`umask 077`/`chmod 700`）、`rollback()` 强制 `systemctl reset-failed inferbench-agent.service`、`releases/` 轮转保护 `$PREV_TARGET`、`--co-located-with-control` 显式跳过 release/current/prune 且禁用自身 `ROLLBACK_ARMED` 独立回滚、独立模式 `ROLLBACK_ARMED` 接入 `EXIT` trap、`LOCAL_HEALTH_SCHEME="http"` 解耦、Agent 看门狗（`ok is True` + `agent_version`）；
    - `inferbench-service.sh`：`start_process()` 启动 `nohup` 前关闭非 stdio FD 防 FD 继承锁死。
  - **PR 同步文档（对齐 `AGENTS.md` §4）**：同步更新 `deploy/EGM.md`、`docs/deployment.md`、`.agents/skills/inferbench-init/`、`inferbench/EGM.md`、`.agents/skills/inferbench-qa/`。
- **验收门禁**：
  - `bash -n deploy/*.sh` 全部通过；
  - 打包与边界回归测试（对齐 `AGENTS.md:67`）：`.venv/bin/pytest -q tests/inferbench/test_artifact_profiles.py tests/inferbench/test_artifact_payload_policy.py tests/inferbench/test_full_platform_agent_bank.py tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_dsh_closed_loop.py`；
  - 单测覆盖：自定义端口/目录/HTTPS/mode/纯 `agent` 统一入口零参数升级继承、`--port`/`--token` 变更时仍准确命中旧门禁、`cluster_token_dependency` 拒绝个人 Token、`ROLLBACK_ARMED` 分阶段守卫（Step 2/3 中途失败直接重启旧服、Step 4/5 失败全量恢复）、备份目录 `0700` 权限、SQLite + `users.json` + 全量配置与 `agent.env` 快照无损回滚、All-in-One handoff 协同回滚（无双回滚竞争）与延迟播种零污染、`systemctl reset-failed` 防死锁；
  - Docker 容器端到端实测：`v1.6.0` → `v1.6.1` 原地无参升级，验证配置、`users.json`、历史实验与双架构种子库 100% 保留。

### Phase 2：Agent 原生自升级（OTA）+ 控制面批量滚动编排
- **核心改动**：
  - `inferbench/domain/models.py` & `inferbench/ports/transport.py`：`Node` 新增 `draining_rollout_id: str = ""` 并更新 `Node.to_dict()`；`NodeCapabilities` 扩充 `service_manager`/`install_root`/`is_control_host`/`co_located`/`roles` 及安全布尔 `from_dict()`；扩展自升级传输端口方法。
  - `inferbench/adapters/storage/migrations/006_upgrade_rollouts.sql` & `sqlite_repo.py`：注册 `_MIGRATION_006`、`cancelling`、`allow_downgrade`、`upgrade_id`、`attempt_count`、`UNIQUE(rollout_id, node_id)`、`nodes.draining_rollout_id`、CAS 方法 `acquire_node_draining_rollout()` / `release_node_draining_rollout()`（确保 `upsert_node()` 不覆盖 `draining_rollout_id`）；同步更新 `offline_kit_builder.py` 的 `CONTROL_PLANE_REQUIRED_PATHS` 与 `render_role_quickstart()`。
  - `inferbench/application/agent_upgrade.py`（新增用例）：版本漂移规划（含 `ahead`/`co_located`/`offline`）、同宿隔离、无死锁金丝雀（`skipped` 顺延 / 失败即刻熔断）+ 并发调度、节点 `draining` 排空（终态必释放）与超时转 `skipped`、失败熔断（仅 `running` 生效不覆盖 `cancelling`）、`retry-failed` 轮换 `upgrade_id`、跨批次节点互斥、重启全中间态收敛。
  - `inferbench/interfaces/cli/main.py`：`build_parser()` 与 `_cmd_serve_agent()` 绑定并注入 `INFERBENCH_INSTALL_ROOT`/`INFERBENCH_ENV_DIR`/`INFERBENCH_SERVICE_MANAGER`/`INFERBENCH_IS_CONTROL_HOST` 与 `control_url` 至 `NodeAgentService`，构造 `ControlPlaneRegistrar(...)` 时注入 `upgrade_status_fn=svc.get_upgrade_summary`；`_cmd_serve_control()` 启动路径紧随 `reconcile_orphaned_jobs/exports()` 调用 `svc.reconcile_orphaned_upgrade_rollouts()` 与 `platform-state.json` 崩溃自愈对账（在线 Agent 自动 OTA 触发放在 FastAPI `_lifespan` `fleet_observer.start()` 后与 `POST /v1/system/platform-upgrade/finalize` 双路径幂等收敛）。
  - `inferbench/interfaces/agent_api/app.py` & `registrar.py`：`NodeAgentService.__init__` 接收 `control_url`（执行 `.strip().rstrip("/")`）/`install_root`/`env_dir`/`service_manager`/`is_control_host`（复用 `self._work_root`）并在 `capabilities()` 统一输出 `service_manager`/`install_root`/`is_control_host`/`co_located`；实现启动全态崩溃对账（`downloading` + `installing`）；新增专用 `_auth_strict_protocol`、全局单向锁序（`_upgrade_lock` → `_watchdog` → `_jobs_lock`）、`/v1/self-upgrade`（含 `size_bytes`、同 `upgrade_id` 幂等短路优先于 `.upgrade.lock` 校验及锁内同步原子落盘初始 `state.json`）、`/v1/self-upgrade/status`、`_upgrade_in_progress` 全窗口防 TOCTOU 租约拦截、复用标准扁平 `ErrorEnvelope(layer=ErrorLayer.NODE_AGENT, ...).to_dict()`、`state.json` 异步错误码、禁重定向 + `Range` 续传下载、外部清理历史失败瞬态单元、Python `fcntl.flock(O_CLOEXEC)` 包装器 + 路径透传、日志脱敏（`<= 4096B`）；`registrar.py` 优先消费 `capabilities()` 上报能力字段与 `upgrade_status_fn` 心跳摘要（`idle` 省略）。
  - `inferbench/adapters/transport/http_node_client.py` & `inferbench/interfaces/control_api/{routes_nodes,service,schemas,app}.py`：扩展 `app.py:188-218` 既有 `GET /v1/nodes/agent-packages/{package_ref}/download`（兼容 `package_id` 与 `filename`，复用索引缓存 SHA-256，放行 `X-Enrollment-Code`/全局集群令牌/`node_token`，可选 `X-Protocol-Version` 主版本不兼容返 `422`，补返 `X-InferBench-Version`）并让 `http_node_client.py` 调用 `/v1/self-upgrade*` 复用 `token_resolver` 且在 `_request_json()` 保留扁平 `ErrorEnvelope` 语义 `code`；新增批量 OTA 编排路由（与 `.platform-upgrade.lock` 双向互斥）与 5 个 `/v1/system/*` 平台升级端点（含 `POST /v1/system/platform-upgrade/finalize` 内部回调、FastAPI `_lifespan` 兜底检查、流式上传 `413` 体积上限、先锁后检防 TOCTOU、权限/磁盘/降级预检、`platform-state.json` 崩溃对账与脱离升级器）；更新 `routes_nodes.py:103-123` 在 `await request.body()` **之前**拦截 `inferbench-installer-*.tar.gz` 并返回 HTTP `422`。
  - **PR 同步文档（对齐 `AGENTS.md` §4）**：同步更新 `inferbench/EGM.md`、`docs/architecture.md`。
- **验收门禁**：
  - `.venv/bin/pytest -q tests/inferbench/test_clean_architecture_boundaries.py tests/inferbench/test_agent_skills_sync.py` 通过；
  - 单测覆盖：SHA-256/清单篡改异步转 `PACKAGE_INTEGRITY_FAILED`、`follow_redirects=False`、跨架构拒绝、默认降级拒绝与 `allow_downgrade` 持久化、同宿 `409 CO_LOCATED_CONTROL_HOST`、纯 CLI 参数启动仍正确上报 `is_control_host`/`service_manager`/`install_root`、同 `upgrade_id` 持锁期重试幂等返 `202` 与锁内同步落盘 `state.json`、`ErrorLayer.NODE_AGENT` 扁平错误信封、单向锁序防 TOCTOU、`downloading`/`installing` 崩溃启动对账、Python `O_CLOEXEC` 持锁防 `process` 模式 FD 继承死锁、`retry-failed` 轮换 `upgrade_id`、金丝雀 `skipped` 顺延与失败即刻熔断、`cancelling` 免疫熔断覆盖、心跳不覆盖 `draining_rollout_id`、CAS 排空锁与终态必释放、双模式脱离升级与失败回滚、注册码 `node_token` 节点正常完成 OTA 下载与 `/v1/self-upgrade`、`POST /v1/system/installer-packages/upload` 流式分块写盘校验、`POST /v1/nodes/agent-packages/upload` 误传 installer 包返回 `422`、`409 PLATFORM_UPGRADE_IN_PROGRESS` 并发锁、`platform-state.json` 崩溃自愈对账与 `auto_upgrade_agents` 经 `/v1/system/platform-upgrade/finalize` 与 `_lifespan` 双路径共享 `ota_idempotency_key` 精确幂等触发一次且不与 `uvicorn`/`fleet_observer` 启动竞态、`http_node_client.py` 保留扁平 `ErrorEnvelope.code`、平台升级与 `upgrade-rollouts` 双向互斥；
  - 本地多节点仿真（`x86_64` + `aarch64` + 同宿 All-in-One）实跑 `v1.6.0` → `v1.6.1` 免 SSH 批量 OTA 闭环通过。

### Phase 3：Web UI 批量一键更新 + CLI / Skills 契约同步
- **核心改动**：
  - `inferbench/interfaces/control_api/app.py`：在 `app.mount("/")` 前注册显式 `GET /` 与 `GET /index.html` 路由，将 `index.html` 本地 `./` `.js`/`.css`/`.svg` 的 `href`/`src` 已有 `v=<existing>` 改写为 `?v=<__version__>-<existing>`（无则追加 `?v=<__version__>`），并显式设置 `Cache-Control: no-cache` 响应头。
  - `inferbench/interfaces/web_ui/app-upgrade.js`（新增）、`app-nodes.js`、`index.html`、`styles.css`：上线版本漂移横幅、排空/同宿/超前/版本徽标、免 SSH 两阶段批量更新弹窗，以及仅管理员可见的独立「平台升级」入口与统一进度面板（消费 `/v1/system/*` 并与既有 `inferbench-agent-*.tar.gz` 上传入口严格隔离；在 `app-nodes.js:handleAgentPackageUpload()` 发包前拦截 `inferbench-installer-*` 并清理 `app-nodes.js:432-446` 旧 `.run` 提示文案；同步将 `app-upgrade.js` 加入 `CONTROL_PLANE_REQUIRED_PATHS`）。注：既有 `origin/main` 基线 `app-nodes.js` 当前已为 `1034` LOC，Phase 3 需保持新增 `app-upgrade.js <= 800` LOC 且仅向 `app-nodes.js` 添加轻量挂载钩子（或顺带将 `app-nodes.js` 拆分回 `<= 800` LOC）。
  - `inferbench/interfaces/cli/cmd_api_upgrade.py`（新增）、`cmd_api.py`、`control_client.py`（含 stderr 版本差异提示）、`inferbench/interfaces/dsh_skills/tool_contract.json`、`.agents/skills/inferbench-{fleet,init}/`、`docs/architecture/inference-optimization/inferbench-agent-skills.md`、`AGENTS.md`（同步更新 `tool_contract.json` 工具计数）。
- **验收门禁**：
  - `node --check inferbench/interfaces/web_ui/app*.js`；
  - 受控模块行数校验（`inferbench/interfaces/cli/cmd_api.py`、`inferbench/interfaces/cli/main.py`、`inferbench/interfaces/web_ui/app-upgrade.js` 与除存量基线 `app-nodes.js` 外的其余 `app*.js` 均 `<= 800` LOC；`app-nodes.js` 若未拆解则相对既有 `1034` LOC 基线仅允许轻量挂载增量）；
  - `.venv/bin/ruff check .` 与全量 `.venv/bin/pytest -q`（含 `test_agent_skills_sync.py`、`test_cli_and_skills.py`、`test_dsh_closed_loop.py`、`test_full_platform_agent_bank.py`）。
