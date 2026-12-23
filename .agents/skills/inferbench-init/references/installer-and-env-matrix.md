# 安装器参数、环境变量矩阵与故障排查

> 全部官方发行物与场景选择见 [installation-scenario-matrix.md](installation-scenario-matrix.md)。

## 1. `deploy/install-inferbench.sh` 常用参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--kit-tar` | 必填 | 自包含 offline kit 或 installer/control/agent 角色归档 `.tar.gz`（本地兼容 `.run` 会把内嵌的同一份 kit 自动传入） |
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

安装成功后会登记 Agent 安装包：把当前安装归档（或同目录的角色归档 / offline kit `.tar.gz`，本地兼容 `.run` 亦可）与每架构最新的 `inferbench-installer-<arch>-*.tar.gz` 或 `.run`（缺失时回退 `inferbench-agent-<arch>-*.tar.gz`/`.run`）硬链或复制到 `<install-root>/kits`（或 `INFERBENCH_AGENT_PACKAGES_DIR` 首项），并在 `control.env` 写入 `INFERBENCH_AGENT_PACKAGES_DIR`。混合架构集群把两个架构的角色 `.tar.gz` 放在同一目录、解压控制面架构的 installer 归档并执行 `deploy/install-inferbench.sh --kit-tar <archive>` 后即可直接 SSH 部署，无需手工上传。

### `deploy/bootstrap-agent.sh`（Agent 单角色）

| 参数 | 说明 |
|---|---|
| `--control-url` | 必填；控制面 URL（`http://` 或 `https://`） |
| `--token-file` / `INFERBENCH_INSTALL_TOKEN` / `--token`（兼容） | 必填其一；优先 `--token-file`（权限 `600`）或环境变量，避免明文进历史 |
| `--kit-tar` | 必填；offline kit 或 agent 角色 `.tar.gz` |
| `--mode agent` | 兼容统一入口参数，仅接受 `agent` |
| `--node-id` / `--host-ip` / `--vendor` / `--port` | 节点身份、通告 IP、`hygon`/`ascend`、Agent 监听端口（默认 `8810`） |
| `--install-root` / `--work-dir` / `--env-dir` | 安装根、工作目录、环境文件目录 |
| `--dsh-group` | 可读 `dsh-client.env`（`640`）的用户组；与 `install-control.sh` 语义一致 |
| `--service-manager` / `--python-bin` / `--version` / `--keep-releases` / `--allow-non-root` | 同统一安装器 |

独立 Agent 安装同样会写入 `<env-dir>/dsh-client.env`（`PATH`、`INFERBENCH_BIN`、`INFERBENCH_CONTROL_URL`、`INFERBENCH_SKILLS_DIR`、`INFERBENCH_ENV_FILE` 与个人 Token 提示，**不含管理员 Token**），并在写入前备份旧文件、失败时回滚。节点本机的 `inferbench` wrapper 会导出 `INFERBENCH_ENV_FILE`，因此无需手工导出控制面 URL 即可使用 `inferbench api` / `doctor`；个人 Token 由使用者通过 `INFERBENCH_TOKEN` 提供。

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
| `INFERBENCH_AGENT_PACKAGES_DIR` | Control | SSH 部署扫描/上传 Agent 安装包的首选目录；支持 `:` 分隔多目录；`install-control.sh` 默认写入 `<install-root>/kits` 并自动登记同目录每架构最新的 `.tar.gz` 角色归档（本地兼容 `.run` 亦可） |
| `INFERBENCH_SSH_PASSWORD` | CLI | `ssh-test` / `deploy-agent` 密码来源（严禁明文 argv） |
| `INFERBENCH_TOOLCHAIN_ROOT` / `INFERBENCH_TOOLCHAIN_PYTHON` | Control / Agent | 外部压测工具链路径 |
| `INFERBENCH_SKILLS_DIR` | Control / CLI | 技能目录；安装器写入 `<install-root>/current/.agents/skills`，wheel 环境可手工指向源码仓库 `.agents/skills` |
| `INFERBENCH_LEDGER_TOKEN` | 可选 | `publication export --portal-url` Bearer Token |
| `DSH_SKILLS_TARGET` | 可选（`install-control.sh`） | 若非空，控制面安装后把 `current/.agents/skills/inferbench-*` 软链到该目录 |

## 4. 常见初始化故障排查

| 症状 | 原因 | 处置 |
|---|---|---|
| `client_env: FAIL` | `dsh-client.env` 存在但当前用户无读权限 | 使用 `--dsh-group <你的组>` 重装，或按提示执行 `sudo chgrp $(id -gn) <env-file>`；也可设置 `INFERBENCH_ENV_FILE` |
| `client_env: WARN` | 缺少 `dsh-client.env` 或其中没有 `INFERBENCH_CONTROL_URL` | 用角色 `.tar.gz` 安装入口（`install-inferbench.sh` / `install-control.sh` / `bootstrap-agent.sh`）生成；wheel/源码环境手工创建 env 文件并设置 `INFERBENCH_ENV_FILE` |
| `skills_and_contract: WARN` | wheel/sdist 未携带 Skills，或 `INFERBENCH_SKILLS_DIR` 未指向含 `inferbench-*` 的目录 | 离线全功能请改用角色 `.tar.gz` / offline kit；Python 集成请设置 `INFERBENCH_SKILLS_DIR=<repo>/.agents/skills` |
| `external_toolchains: WARN` | 控制机未安装便携工具包或未配置 `INFERBENCH_TOOLCHAIN_ROOT` | 使用完整 `--self-contained` 安装包或执行 `inferbench toolchain status` 检查；最小 K8s 验收镜像允许该 WARN |
| `control_plane: FAIL` | 控制面未启动、端口不匹配或 Token 不一致 | 检查 `inferbench-service control status` / `logs 100` 及 `control.env` Token |
| 容器中 systemd 报错 | 容器未运行 PID 1 systemd | 追加 `--service-manager process`（`auto` 模式下通常会自动切换）；`none` 模式需手工启动进程 |
| `inferbench-service` 报 unsupported manager `none` | 使用了 `--service-manager none` 静态铺包 | `none` 不写 manager 元数据；改用 `inferbench serve-control` / `serve-agent` 或重新以 `process`/`systemd` 安装 |
| Agent 健康但未上线 | `control_url` 不可达、防火墙拦截或 Token 不符 | 核对 `agent.env` 的 `INFERBENCH_CONTROL_URL` 与控制面 `8800/tcp` 连通性；复查 `inferbench api nodes` |
| `deploy-agent` 报找不到安装包 | `INFERBENCH_AGENT_PACKAGES_DIR`、`state_dir/kits`、`/opt/inferbench/kits`、`dist/kits` 均无目标架构包（报错会列出已检测到的架构） | 按提示在 Web UI「上传安装包」或 `upload-agent-package` 上传 `inferbench-installer-<目标架构>-*.tar.gz`（或 `inferbench-agent-<目标架构>-*.tar.gz`）；或把两个架构角色归档放同一目录、解压控制面架构 installer 归档后以 `deploy/install-inferbench.sh --kit-tar <archive>` 重跑，自动登记 `<install-root>/kits`；包名需含 `inferbench` 且带 `x86_64`/`amd64` 或 `aarch64`/`arm64`；`control` 单角色包会被排除 |
| `deploy-agent` 后节点装成控制面 | 旧版本对统一安装包未传 `--mode agent` | 当前版本对 `.tar.gz` 归档自动解出 `deploy/bootstrap-agent.sh` 并以 `--kit-tar <archive> --mode agent` 调用；本地兼容 `.run` 也固定追加 `--mode agent`。若仍异常，检查是否为旧控制面并升级 |
| `deploy-agent` 返回 `installed=true` 但 `agent_verified=false`，或节点始终不上线 | 远端 Agent 的 `control_url` 不可达；常见原因是控制面主机本地 CLI 的 `INFERBENCH_CONTROL_URL=http://127.0.0.1:8800` 被回落到远端 | 在 `deploy-agent` 显式传 `--target-control-url http://<CONTROL_REACHABLE_IP>:8800`，确认目标节点到该地址的 TCP 8800 连通与 Token 一致后重新部署；每个远程节点单独验证 `agent_verified=true` 与 `api nodes` 的 `online` |
| macOS 上 `doctor --strict` 失败 | macOS 分析包只携带 `analysis` 依赖与 2 个 Skills，不含控制面 | 这是预期边界；改用 `./bin/inferbench --version` 与 `analyze` / `warehouse` 冒烟验收 |
