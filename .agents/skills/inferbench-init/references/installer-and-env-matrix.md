# 安装器参数、环境变量矩阵与故障排查

## 1. `deploy/install-inferbench.sh` 常用参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `--mode` | `all` | `all`（控制面+本机 Agent）/ `control` / `agent`（兼容 `join`） |
| `--install-root` | `/opt/inferbench` | 版本化安装根目录（原子 `releases/` + `current`） |
| `--env-dir` | `/etc/inferbench` | 环境文件目录 |
| `--service-manager` | `auto` | `auto` / `systemd` / `process` / `none` |
| `--control-port` / `--agent-port` | `8800` / `8810` | 监听端口（也兼容 K8s `tcp://host:port` 环境变量） |
| `--advertise-host` | 自动探测 | 写入控制面 URL 与 `dsh-client.env` 的地址 |
| `--token-file` | 自动生成/复用 | 从权限 `600` 文件读取 URL-safe 集群 Token |
| `--state-dir` | `<root>/state` 或 `/var/lib/inferbench` | 控制面 SQLite 与产物根目录 |
| `--work-dir` | 节点默认工作目录 | Agent 作业工作目录 |
| `--dsh-group` | 无 | 可读 `dsh-client.env`（640）的用户组 |
| `--python-bin` | 包内自带 Python 3.14 | 显式覆盖宿主 Python 解释器 |
| `--keep-releases` | `3` | 保留的历史 release 数量 |
| `--allow-non-root` | 关闭 | 允许非 root 用户使用自定义安装目录 |

## 2. 环境变量速查

| 变量 | 组件 | 说明 |
|---|---|---|
| `INFERBENCH_CONTROL_URL` | CLI / Agent | Control Plane 基础 URL |
| `INFERBENCH_CLUSTER_TOKEN` | 全部 | 集群共享 Token（恒定时间比对） |
| `INFERBENCH_ENV_FILE` | CLI | 覆盖默认 `/etc/inferbench/dsh-client.env` |
| `INFERBENCH_CONTROL_PORT` / `INFERBENCH_AGENT_PORT` | Control / Agent | 监听端口（默认 `8800` / `8810`） |
| `INFERBENCH_NODE_ID` / `INFERBENCH_VENDOR` / `INFERBENCH_HOST_IP` | Agent | 节点 ID、`hygon`/`ascend`、通告 IP |
| `INFERBENCH_STATE_DIR` / `INFERBENCH_AGENT_WORK_DIR` | Control / Agent | 状态与工作目录 |
| `INFERBENCH_AGENT_PACKAGES_DIR` | Control | SSH 部署扫描 Agent 安装包的首选目录 |
| `INFERBENCH_SSH_PASSWORD` | CLI | `ssh-test` / `deploy-agent` 密码来源（严禁明文 argv） |
| `INFERBENCH_TOOLCHAIN_ROOT` / `INFERBENCH_TOOLCHAIN_PYTHON` | Control / Agent | 外部压测工具链路径 |
| `INFERBENCH_SKILLS_DIR` | Control / CLI | 技能目录（默认指向 `current/.agents/skills`） |
| `INFERBENCH_LEDGER_TOKEN` | 可选 | `publication export --portal-url` Bearer Token |

## 3. 常见初始化故障排查

| 症状 | 原因 | 处置 |
|---|---|---|
| `client_env: FAIL` | `/etc/inferbench/dsh-client.env` 存在但当前用户无读权限 | 按提示执行 `sudo chgrp $(id -gn) /etc/inferbench/dsh-client.env` 或设置 `INFERBENCH_ENV_FILE` |
| `external_toolchains: WARN` | 控制机未安装便携工具包或未配置 `INFERBENCH_TOOLCHAIN_ROOT` | 使用完整 `--self-contained` 安装包或执行 `inferbench toolchain status` 检查 |
| `control_plane: FAIL` | 控制面未启动、端口不匹配或 Token 不一致 | 检查 `inferbench-service control status` / `logs 100` 及 `control.env` Token |
| 容器中 systemd 报错 | 容器未运行 PID 1 systemd | 追加 `--service-manager process`（`auto` 模式下通常会自动切换） |
| Agent 健康但未上线 | `control_url` 不可达、防火墙拦截或 Token 不符 | 核对 `agent.env` 的 `INFERBENCH_CONTROL_URL` 与控制面 `8800/tcp` 连通性 |
