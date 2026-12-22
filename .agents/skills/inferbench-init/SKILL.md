---
name: inferbench-init
description: 执行 InferBench 控制面与执行面 Day-0 初始化、自解压 .run/tar.gz 离线安装、源码开发环境搭建、客户端 dsh-client.env 配置、inferbench-service 服务管理与失败回滚，以及 inferbench doctor --strict 6/6 就绪门禁验收时使用；不负责实验规划、SSH 批量扩容（转 $inferbench-fleet）或离线证据分析。
---

# InferBench 初始化与 Day-0 交付指引

覆盖从零部署 Control Plane 与本机执行面的完整无 UI 路径，确保安装完成后 Agent 与 CLI 立即可用。

> **macOS 边界**：Apple Silicon macOS 不在本技能的安装路径内，只做离线分析与本机 K8s 仿真宿主，使用 Release 附带的 `inferbench-analysis-macos-arm64-<date>.tar.gz`（解压后 `./bin/inferbench`，详见 `$inferbench-analysis`）。不存在 macOS 原生 Control Plane、systemd/launchd 托管或 macOS `.run` 安装器；本技能路径 A/B/D 的 `.run` 与 `inferbench-offline-kit-*.tar.gz` 仅面向 Linux `x86_64` / `aarch64`。

## 1. 四种初始化路径

### 路径 A：离线自解压 `.run` 安装器（生产推荐）

先做离线校验，再按角色执行（`--mode all | control | agent`）：

```bash
# 0) 仅校验 SHA-256 载荷，不修改系统
bash inferbench-installer-x86_64-<date>.run --verify-only

# 1) 单机开箱即用（Control Plane + 本机 Agent + 自动生成 Token + 注册校验）
sudo bash inferbench-installer-x86_64-<date>.run --mode all

# 2) 仅控制面（对外通告地址）
sudo bash inferbench-installer-x86_64-<date>.run --mode control --advertise-host <CONTROL_IP>

# 3) 非 root 自定义根目录（状态/配置/日志全部落在安装根内）
./inferbench-installer-x86_64-<date>.run --mode all \
  --install-root "$HOME/inferbench" --control-port 18800 --agent-port 18810

# 4) 容器/受限主机（无 systemd）强制纯进程托管
sudo bash inferbench-installer-x86_64-<date>.run --mode all --service-manager process
```

### 路径 B：离线 `tar.gz` 安装

```bash
tar -xzf inferbench-offline-kit-x86_64-<date>.tar.gz \
  deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh deploy/inferbench-service.sh
sudo bash deploy/install-inferbench.sh --kit-tar ./inferbench-offline-kit-x86_64-<date>.tar.gz --mode control
```

### 路径 C：源码/开发 Loopback 启动

```bash
python -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[dev]"   # 按需可选 .[control] / .[agent] / .[analysis]
export INFERBENCH_CLUSTER_TOKEN="$(python -c 'import secrets; print(secrets.token_hex(24))')"

# 终端 1：控制面
inferbench serve-control --state-dir ./var/control --host 127.0.0.1 --port 8800
# 终端 2：节点代理（同 Token，自动注册与心跳）
inferbench serve-agent --node-id demo-node --vendor hygon \
  --control-url http://127.0.0.1:8800 --host-ip 127.0.0.1 --port 8810 \
  --work-dir ./var/agent --host 127.0.0.1
```

### 路径 D：独立 Agent 节点加入（离线）

将主安装器与权限 `600` 的 Token 文件复制到算力节点后执行（详情见 `$inferbench-fleet`）：

```bash
sudo bash inferbench-installer-x86_64-<date>.run --mode agent \
  --control-url http://<CONTROL_IP>:8800 \
  --token-file /root/inferbench.token \
  --node-id <NODE_ID> --host-ip <NODE_IP>
```

## 2. 客户端环境自动加载与权限

- 配置文件优先级：**显式 CLI 参数 → 进程环境变量 → env 文件（`INFERBENCH_ENV_FILE` 或 `/etc/inferbench/dsh-client.env`）**。
- 权限要求：`control.env` / `agent.env` 为 `chmod 600`；`/etc/inferbench/dsh-client.env` 为 `chmod 640`（可通过 `--dsh-group` 授权读取组）。
- 本地开发请复制 `.env.example` 为 `.env`（`chmod 600`），严禁将真实 IP/主机/Token 提交进仓库。

## 3. 服务托管、升级与自动回滚

`inferbench-service` 在 systemd 与纯进程托管模式下提供一致接口：

```bash
inferbench-service control status
inferbench-service agent logs 100
inferbench-service control restart
```

每次安装解压至 `releases/<timestamp>_<pid>` 并原子切换 `current` 软链；升级后执行 60s 健康检查，失败自动回滚至上一 release 与 env 文件并重启旧服务。SQLite 状态位于 `--state-dir`，升级不覆盖。

## 4. Day-0 必过验收门禁

```bash
inferbench doctor --strict
inferbench api health
inferbench api nodes
```

`inferbench doctor --strict` 需六项全部 PASS：`python_runtime`、`core_dependencies`、`client_env`、`skills_and_contract`、`external_toolchains`、`control_plane`。任一 WARN 也会返回非零退出码。

## 5. 强制红线

- 严禁在命令行或日志回显真实 `INFERBENCH_CLUSTER_TOKEN`；传递 Token 优先使用 `--token-file`（权限 `600`）。
- 控制面运行期间禁止直接打开 `state_dir/inferbench.db` 或 `telemetry.db` 写入；所有操作走 `inferbench api` 或 `inferbench-service`。
- 禁止用 `--source-only` 产物尝试生成 `.run` 自解压包（会 fail-closed）。

## 6. 参考速查

- `install-inferbench.sh` 全参数、环境变量全表与常见故障排查：[references/installer-and-env-matrix.md](references/installer-and-env-matrix.md)
