# 安装器参数、环境变量矩阵与故障排查

> 全部官方发行物与场景选择见 [installation-scenario-matrix.md](installation-scenario-matrix.md)。

## 1. `deploy/install-inferbench.sh` 常用参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--kit-tar` | 必填 | canonical 自包含 `inferbench-installer-<arch>-*.tar.gz` 或完整独立 `inferbench-agent-<arch>-*.tar.gz`（本地开发兼容 `.run` 会把内嵌的同一份 kit 自动传入） |
| `--mode` | `all` | `all`（控制面 + 本机 Agent）/ `control` / `agent`（兼容 `join`） |
| `--install-root` | `/opt/inferbench` | 版本化安装根目录（原子 `releases/` + `current`） |
| `--env-dir` | `/etc/inferbench`（非 root 为 `<root>/etc/inferbench`） | 环境文件目录 |
| `--service-manager` | `auto` | `auto` / `systemd` / `process` / `none` |
| `--control-port` / `--agent-port` | `8800` / `8810` | 监听端口（也兼容 K8s `tcp://host:port` 环境变量） |
| `--port` | 无 | 兼容别名：`agent` 模式映射到 Agent 端口，其余映射到 Control 端口 |
| `--advertise-host` | 自动探测 | 写入控制面 URL 与 `dsh-client.env` 的地址 |
| `--token-file` / `--token`（兼容） | 自动生成/复用 | 集群 Token；`agent` 模式必须提供其一或 `INFERBENCH_INSTALL_TOKEN`；优先 `--token-file`（权限 `600`），避免明文进历史 |
| `--state-dir` | `/var/lib/inferbench`（非 root 为 `<root>/state`） | 控制面 SQLite 与产物根目录 |
| `--work-dir` | 节点默认工作目录 | Agent 作业工作目录 |
| `--node-id` / `--host-ip` / `--vendor` | 主机名 / 自动探测 / `hygon` | Agent 身份与通告信息 |
| `--dsh-group` | 无 | 可读 `dsh-client.env`（`640`）的用户组；`control` 与 `agent` 子安装器均接收该参数 |
| `--python-bin` | 包内自带 Python 3.14 | 显式覆盖宿主 Python 解释器 |
| `--keep-releases` | `3` | Agent 保留的历史 release 数量 |
| `--allow-non-root` | 关闭 | 允许非 root 使用自定义安装目录（统一入口检测到非 root 时会自动开启并要求自定义 `--install-root`） |
| `--version` | 时间戳 + PID | 版本目录标识，仅允许字母、数字、`.`、`_`、`-` |

## 2. 角色安装器参数

### `deploy/install-control.sh`（控制面单角色）

`--kit-tar`、`--port`、`--token`、`--token-file`、`--install-root`、`--state-dir`、`--env-dir`、`--advertise-host`、`--service-manager`、`--dsh-group`、`--python-bin`、`--version`、`--allow-non-root`。

canonical installer 安装时先校验完整 payload 与内嵌种子库（`agent-packages/SHA256SUMS`）：`agent-packages/<opposite-arch>/inferbench-agent-<opposite-arch>-<version>-<date>.tar.gz` 是原样内嵌的 opposite 架构完整 Agent（`embedded`），校验后复制/硬链到 `<install-root>/kits`（或 `INFERBENCH_AGENT_PACKAGES_DIR` 首项）。本机架构 Agent 归档不占用安装包体积，由 `agent_bank_export.py` 在 finalize 阶段从已安装 release 的完整 payload 现场导出（`kit=inferbench-agent`、`role=agent`、agent 版 `QUICKSTART.md`、无 `agent-packages/`、排除 `__pycache__`/`*.pyc`），文件名中的版本号与日期取自内嵌 opposite 包并与 manifest `inferbench_version` 校验一致；若目标目录已有同架构、同版本、清单合法的包则跳过导出。`verify_platform_agent_coverage` 按目标版本要求 x86_64 与 aarch64 两个完整包同时存在（仅缺架构、仅旧版本或版本号/日期不匹配均失败）；严格安装无法解析目标版本时在播种前 fail-closed，且只统计 `inferbench-agent-*.tar.gz`（不接受 installer 归档），版本前缀按字面量匹配。在 `control.env` 写入 `INFERBENCH_AGENT_PACKAGES_DIR`。manifest 的 `agent_packages` 若声明了种子但任一 x86_64/aarch64 目标版本完整包缺失，严格安装以非零失败（`INFERBENCH_REQUIRE_AGENT_BANK=0` 仅用于本地兼容调试，不应绕过生产门禁）。无须把另一架构角色归档手工放同目录，也无须上传后才可部署。

### `deploy/bootstrap-agent.sh`（Agent 单角色）

| 参数 | 说明 |
|---|---|
| `--control-url` | 必填；控制面 URL（`http://` 或 `https://`） |
| `--token-file` / `INFERBENCH_INSTALL_TOKEN` / `--token`（兼容） | 必填其一；优先 `--token-file`（权限 `600`）或环境变量，避免明文进历史 |
| `--kit-tar` | 必填；canonical 完整独立 `inferbench-agent-<arch>-*.tar.gz`（统一 installer 也可以 `--mode agent` 方式用于手工安装） |
| `--mode agent` | 兼容统一入口参数，仅接受 `agent` |
| `--node-id` / `--host-ip` / `--vendor` / `--port` | 节点身份、通告 IP、`hygon`/`ascend`、Agent 监听端口（默认 `8810`） |
| `--install-root` / `--work-dir` / `--env-dir` | 安装根、工作目录、环境文件目录 |
| `--dsh-group` | 可读 `dsh-client.env`（`640`）的用户组；与 `install-control.sh` 语义一致 |
| `--service-manager` / `--python-bin` / `--version` / `--keep-releases` / `--allow-non-root` | 同统一安装器 |

独立 Agent 安装同样会写入 `<env-dir>/dsh-client.env`（`PATH`、`INFERBENCH_BIN`、`INFERBENCH_CONTROL_URL`、`INFERBENCH_SKILLS_DIR`、`INFERBENCH_ENV_FILE` 与个人 Token 提示，**不含管理员 Token**），并在写入前备份旧文件、失败时回滚。节点本机的 `inferbench` wrapper 会导出 `INFERBENCH_ENV_FILE`，方便直接执行 `inferbench doctor`；控制面查询统一通过 HTTP API，个人 Token 由使用者通过 `INFERBENCH_TOKEN` 提供。

## 3. 环境变量速查

| 变量 | 组件 | 说明 |
|---|---|---|
| `INFERBENCH_CONTROL_URL` | CLI / Agent | Control Plane 基础 URL |
| `INFERBENCH_TOKEN` | CLI / 远程 Agent | 使用者个人 Token（优先于 `INFERBENCH_CLUSTER_TOKEN`，用于 Agent Skills 与远程 HTTP） |
| `INFERBENCH_CLUSTER_TOKEN` | 全部 | 管理员与 Control Plane → Agent 服务 Token（恒定时间比对） |
| `INFERBENCH_USER_TOKENS_FILE` / `INFERBENCH_ADMIN_NAME` | Control | 轻量多用户 Token 映射文件与管理员显示名 |
| `INFERBENCH_ENV_FILE` | CLI | 覆盖默认 `/etc/inferbench/dsh-client.env` |
| `INFERBENCH_BIN` | CLI / shell | 安装器写入 `dsh-client.env` 的 CLI 路径 |
| `INFERBENCH_CONTROL_PORT` / `INFERBENCH_AGENT_PORT` | Control / Agent | 监听端口（默认 `8800` / `8810`） |
| `INFERBENCH_NODE_ID` / `INFERBENCH_VENDOR` / `INFERBENCH_HOST_IP` | Agent | 节点 ID、`hygon`/`ascend`、通告 IP |
| `INFERBENCH_STATE_DIR` / `INFERBENCH_AGENT_WORK_DIR` | Control / Agent | 状态与工作目录 |
| `INFERBENCH_AGENT_PACKAGES_DIR` | Control | SSH 部署扫描/上传完整 Agent 包的目录；支持 `:` 分隔多目录；canonical installer 的 `--mode all/control` 自动验证内嵌 `agent-packages/SHA256SUMS` 并预置 x86_64 + aarch64 两个完整包到 `<install-root>/kits`，写入 `control.env`；仅替换/轮换种子时才需要显式上传 |
| `INFERBENCH_TOOLCHAIN_ROOT` / `INFERBENCH_TOOLCHAIN_PYTHON` | Control / Agent | 外部压测工具链路径 |
| `INFERBENCH_SKILLS_DIR` | Control / CLI | 技能目录；安装器写入 `<install-root>/current/.agents/skills`，wheel 环境可手工指向源码仓库 `.agents/skills` |
| `INFERBENCH_LEDGER_TOKEN` | 可选 | `publication export --portal-url` Bearer Token |
| `DSH_SKILLS_TARGET` | 可选（`install-control.sh`） | 若非空，控制面安装后把 `current/.agents/skills/inferbench-*` 软链到该目录 |

## 4. 常见初始化故障排查

| 症状 | 原因 | 处置 |
|---|---|---|
| `client_env: FAIL` | `dsh-client.env` 存在但当前用户无读权限 | 使用 `--dsh-group <你的组>` 重装，或按提示执行 `sudo chgrp $(id -gn) <env-file>`；也可设置 `INFERBENCH_ENV_FILE` |
| `client_env: WARN` | 缺少 `dsh-client.env` 或其中没有 `INFERBENCH_CONTROL_URL` | 用 canonical `inferbench-installer-*.tar.gz` / 完整 `inferbench-agent-*.tar.gz` 安装入口（`install-inferbench.sh` / `bootstrap-agent.sh`）生成；wheel/源码环境手工创建 env 文件并设置 `INFERBENCH_ENV_FILE` |
| `skills_and_contract: WARN` | wheel/sdist 未携带 Skills，或 `INFERBENCH_SKILLS_DIR` 未指向含 `inferbench-*` 的目录 | 气隙全功能请改用 canonical 统一 installer 或完整 Agent `.tar.gz`（内含全部 11 Skills）；Python 集成请设置 `INFERBENCH_SKILLS_DIR=<repo>/.agents/skills` |
| `external_toolchains: WARN` | 控制机未安装便携工具包或未配置 `INFERBENCH_TOOLCHAIN_ROOT` | 使用完整 `--self-contained` 安装包或执行 `inferbench toolchain status` 检查；最小 K8s 验收镜像允许该 WARN |
| `control_plane: FAIL` | 控制面未启动、端口不匹配或 Token 不一致 | 检查 `inferbench-service control status` / `logs 100` 及 `control.env` Token |
| 容器中 systemd 报错 | 容器未运行 PID 1 systemd | 追加 `--service-manager process`（`auto` 模式下通常会自动切换）；`none` 模式需手工启动进程 |
| `inferbench-service` 报 unsupported manager `none` | 使用了 `--service-manager none` 静态铺包 | `none` 不写 manager 元数据；改用 `inferbench serve-control` / `serve-agent` 或重新以 `process`/`systemd` 安装 |
| Agent 健康但未上线 | `control_url` 不可达、防火墙拦截或 Token 不符 | 核对 `agent.env` 的 `INFERBENCH_CONTROL_URL` 与控制面 `8800/tcp` 连通性；复查 `GET /v1/nodes` |
| `deploy-agent` 报找不到安装包 | `INFERBENCH_AGENT_PACKAGES_DIR`、`state_dir/kits`、`/opt/inferbench/kits`、`dist/kits` 均无目标架构包（报错会列出已检测到的架构） | 先检查 `control.env` 与种子目录、以及安装日志是否在 seed 校验失败。canonical installer 本应自动预置两个架构；不要手工上传另一个架构 installer 冒充独立 Agent。仅在种子被删除/损坏时调用 `POST /v1/nodes/agent-packages/upload`（`X-Filename: inferbench-agent-<目标架构>-*.tar.gz`）替换；或重跑匹配 Control 架构的 canonical installer。包名需带 `x86_64`/`aarch64` 架构，架构不匹配会被拒绝 |
| `deploy-agent` 后节点装成控制面 | 旧样式统一包的旧 Control 未按 Agent profile 选择安装模式 | 当前 canonical 预置与上传只接受完整独立 Agent；`deploy-agent` 自动解出该包 `deploy/bootstrap-agent.sh` 并以 `--mode agent` 调用。若仍异常，检查 `package_name` 是否为 `inferbench-agent-<target_arch>-*`；若为旧 installer 或 `.run` 则不是 canonical 种子，应从 Release 重新获取并升级 |
| `deploy-agent` 返回 `installed=true` 但 `agent_verified=false`，或节点始终不上线 | 远端 Agent 的 `control_url` 不可达；常见原因是误填了 `http://127.0.0.1:8800` | 在 `POST /v1/nodes/deploy-agent` 请求体显式传 `"control_url": "http://<CONTROL_REACHABLE_IP>:8800"`，确认目标节点到该地址的 TCP 8800 连通与 Token 一致后重新部署；每个远程节点单独验证 `agent_verified=true` 与 `GET /v1/nodes` 的 `online` |
| macOS 上 `doctor --strict` 失败 | macOS 分析包只携带 `analysis` 依赖与 5 个分析/镜像/口径 Skills（含 `.agents/AGENTS.md`），不含控制面 | 这是预期边界；改用 `./bin/inferbench --version` 与 `analyze` / `warehouse` 冒烟验收 |

## 5. 存量原地升级详细机制与命令

- **配置继承优先级**：CLI 显式参数 > 既有 `control.env` / `agent.env` / `*.manager` / `dsh-client.env` > 默认值。未显式传入的端口、Token、`state-dir`、`agent-packages-dir`、`advertised-control-url`（保留原 `http`/`https` scheme）、`node-id`、`host-ip`、`vendor`、`agent-port`、`work-dir`、`is-control-host`、`node-roles`、`install-root`、`env-dir`、`service-manager` 均继承既有实例；管理员自定义的其它 `INFERBENCH_*` 键原样保留。未指定 `--mode` 时按既有 `control.env` / `agent.env` 自动推导；存量纯 `agent` 升级可省略 `--control-url` 与 token。
- **控制面五步安全切换**：① 双目录 `df` 预检 + `GET /v1/system/upgrade-readiness` 在途门禁（检查在途实验、活跃 Study `active_studies`、未完成 Study 回滚日志 `incomplete_study_rollbacks`、升级批次、部署与导出；有阻塞项或探测失败默认退出码 3；确认可中断才追加 `--force-restart-running`）；② 置 `ROLLBACK_ARMED=1` 并停旧控制面（验证原始 PID 已退出或为 zombie 且 systemd unit 非 active）；③ 在 `<state-dir>/backups/pre-upgrade-<old_version>-<ts>/`（`0700`，`umask 077`）静态快照 `inferbench.db`/`telemetry.db`（`sqlite3.Connection.backup()`）、`users.json`、`control.env`、`dsh-client.env`、unit、`bin/*`、`run/*` 与存在的 `agent.env`；④ 原子切换 `current` 并启动新控制面；⑤ 60s 版本看门狗（HTTP 200、`status=="ok"`、`version==inferbench_version`）通过后清除回滚武装并写入/延迟写入 Agent 种子库。
- **自动回滚**：按 `BACKUP_COMPLETE` / `CURRENT_SWITCHED` 分阶段恢复 SQLite 与全部配置快照、清理 `-wal`/`-shm`、必要时切回旧 `current`、`systemctl reset-failed` 防 `start-limit-hit` 后重启旧服务。`EXIT` trap 不再删除备份目录；旧 release 清理（默认保留最新 2 个版本）始终豁免 `current` 与 `PREV_TARGET`。
- **All-in-One handoff**：`install-inferbench.sh` 在 `<state-dir>/backups/` 写 `0600` handoff 文件，调用 `install-control.sh --defer-finalize --handoff-file <path>` 暂缓种子库写入与轮转；`bootstrap-agent.sh --co-located-with-control` 复用已切换的 `current`；本机 Agent `online` 验收通过后 `install-control.sh --finalize-handoff <path>` 收尾；任一失败或中断由 `install-control.sh --rollback-handoff <path>` 恢复旧控制面、旧 Agent 与快照。

```bash
# 远程 HTTP（零 CLI 等价）原地升级
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/system/installer-packages"
curl -sS -X DELETE -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/system/installer-packages/inferbench-installer-x86_64-<old>.tar.gz"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/system/upgrade-readiness"
curl -sS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" \
  -d '{"package_filename":"inferbench-installer-x86_64-<version>-<date>.tar.gz"}' \
  "$INFERBENCH_CONTROL_URL/v1/system/platform-upgrade"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/system/platform-upgrade/status"

# 宿主机本地安装器入口 / 独立 Agent 手动存量升级
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-installer-x86_64-<version>-<date>.tar.gz
sudo bash deploy/bootstrap-agent.sh --kit-tar ./inferbench-agent-aarch64-<version>-<date>.tar.gz
```
