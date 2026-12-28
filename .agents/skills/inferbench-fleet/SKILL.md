---
name: inferbench-fleet
description: 管理 InferBench 算力节点纳管、Agent 安装包上传、SSH 连通预检、一键部署、自举命令生成、心跳与时钟漂移治理、S0 预检、活体模型探活、独占租约与节点删除（Hygon BW1100 / Ascend 910B3）。支持 100% 脱离 Web UI 通过 Control Plane HTTP API（`inferbench api` 可选）完成全部节点操作；不负责实验矩阵设计、实时遥测曲线（转 $inferbench-observability）或离线分析。
---

# InferBench 节点舰队与租约治理（HTTP API 并行，CLI 可选）

负责控制面与常驻 `inferbench-agent` 之间的包管理、SSH 部署、注册、心跳、能力上报、协议协商与互斥租约生命周期。全部动作既可在 Web UI 执行，也可**完全通过 Control Plane HTTP API 执行**（本机已安装 CLI 时 `inferbench api` 是等价快捷方式）。

> **远程执行（任意 Agent，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL`。查看节点、租约、S0 预检与模型探活使用**自己的个人 Token** `INFERBENCH_TOKEN`；节点注册/心跳、安装包上传、SSH 预检与部署、拓扑上报、自举命令和删除节点属于管理操作，必须使用**管理员 Token** `INFERBENCH_CLUSTER_TOKEN`（个人 Token 调用这些接口返回 `403`）。请求头带 `X-Cluster-Token: $TOKEN`（或 `Authorization: Bearer $TOKEN`）与 `X-Actor: dsh_agent`。先 `GET /v1/agent/manifest` 发现 skills 与契约；下文 `inferbench api ...` 仅为本地 CLI 等价快捷方式。

## 1. 核心接口与 CLI 完整映射

| 动作 | HTTP 端点 | CLI（`inferbench api`，可选） |
|---|---|---|
| 查询节点目录 | `GET /v1/nodes` | `inferbench api nodes` |
| 手动注册节点（兜底） | `POST /v1/nodes/register` | `inferbench api register-node --node-json <file>` |
| 活体模型探活 | `GET /v1/nodes/{node_id}/models` | `inferbench api models --node-id <id> [--ports 8000,8001]` |
| 触发 S0 只读摸底 | `POST /v1/nodes/{node_id}/preflight` | `inferbench api preflight --node-id <id>` |
| 生成单行自举命令 | `POST /v1/nodes/bootstrap-command` | `inferbench api bootstrap --kit-tar <tar> --node-id <id> --host-ip <ip>` |
| 列出 Agent 安装包 | `GET /v1/nodes/agent-packages` | `inferbench api agent-packages [--arch x86_64\|aarch64]` |
| 上传 Agent 安装包 | `POST /v1/nodes/agent-packages/upload` | `inferbench api upload-agent-package --file <path> [--filename <name>]` |
| SSH 连通性预检 | `POST /v1/nodes/ssh-test` | `inferbench api ssh-test --ssh-host <h> --ssh-user <u>` |
| 发起 SSH 一键部署 | `POST /v1/nodes/deploy-agent` | `inferbench api deploy-agent --node-id <id> --host-ip <ip> --ssh-user <u> --wait` |
| 查询部署任务状态 | `GET /v1/nodes/deploy-agent/{deploy_id}` | `inferbench api deploy-status --deploy-id <did>` |
| 删除节点（租约保护） | `DELETE /v1/nodes/{node_id}` | `inferbench api delete-node --node-id <id>` |

## 2. Agent 安装包选择与上传契约

`agent-packages` / `upload-agent-package` / `deploy-agent` 接受角色 `.tar.gz` 归档（本地兼容 `.run` 亦可）、文件名含 `inferbench`、大小 <= 512 MiB 的包；`control` 单角色包会被自动发现逻辑排除。安装包优先顺序：

| 包 | 适用场景 | 备注 |
|---|---|---|
| `inferbench-agent-<arch>-<date>.tar.gz` | 首选单角色节点安装归档 | 解压后含 `bootstrap-agent.sh`；远程部署自动解出并以 `--kit-tar <archive> --mode agent` 调用 |
| `inferbench-installer-<arch>-<date>.tar.gz` | 统一主安装归档也可作为节点包上传 | 远程以 `--mode agent --kit-tar` 调用，不会把节点误装成控制面 |
| `inferbench-offline-kit-<arch>-<date>.tar.gz` | 需要离线 kit 解包后调用 `deploy/bootstrap-agent.sh` | 远程先解出 `deploy/bootstrap-agent.sh` 再安装；可用 `--kit-tar` 直接手工安装（转 `$inferbench-init`） |

控制面角色 `.tar.gz` 安装流程会把当前安装归档与同目录每架构最新的 `inferbench-installer-<arch>-*.tar.gz`（缺失时回退 `inferbench-agent-<arch>-*.tar.gz`，本地兼容 `.run` 亦可）登记到 `<install-root>/kits`，并在 `control.env` 写入 `INFERBENCH_AGENT_PACKAGES_DIR`：混合架构集群把两架构角色归档放同一目录，解压控制面架构 installer 归档后用 `deploy/install-inferbench.sh --kit-tar <archive>` 安装，即可直接 SSH 部署。目标架构缺包时 `deploy-agent` 报错会列出已检测到的架构并提示上传 `inferbench-installer-<arch>-*.tar.gz`，按提示 `upload-agent-package` 或 Web UI「上传安装包」补齐；显式 `package_path` 架构不一致会被拒绝。

安装成功后目标节点由 `bootstrap-agent.sh` 写入 `<env-dir>/dsh-client.env`（`0640`，含控制面 URL、`INFERBENCH_SKILLS_DIR` 与个人 Token 提示，不含管理员 Token）；节点本机可直接运行 `inferbench doctor --strict` 与 `inferbench-service agent status` 验收。需要非 root 组读取时，在目标节点手工执行安装器并加 `--dsh-group <GROUP>`（`deploy-agent` API 不暴露该参数）。

## 3. SSH 一键纳管 SOP（无 UI，零明文密码）

> **逐节点安装边界**：控制面 `--mode all` 只安装控制面所在主机的本机 Agent；**每个远程算力节点都必须单独安装一次 Agent**。每个节点按实际 CPU 架构选择 `x86_64` / `aarch64` 包，并通过 `deploy-agent --arch <arch>` 逐个纳管，不能假定控制面安装包会自动覆盖远程节点。

**凭据安全硬约束**：CLI **刻意不提供明文 `--ssh-password` 参数**。密码为可选项，仅允许通过以下任一方式传入：
1. 环境变量：`--ssh-password-env`（默认 `INFERBENCH_SSH_PASSWORD`）
2. 权限 `600` 文件：`--ssh-password-file <path>`
3. 标准输入：`--ssh-password-stdin`

上述来源均为空或省略密码时，Control Plane 使用自身默认 SSH 密钥/agent 登录（`PreferredAuthentications=publickey`、`BatchMode=yes`）；提供密码时优先尝试密钥认证，再回退 `password,keyboard-interactive`。远程 Agent 直接调用 HTTP 时，`POST /v1/nodes/ssh-test` 与 `POST /v1/nodes/deploy-agent` 的请求体可包含可选的 `ssh_password` 字段；必须经 HTTPS 或受信内网发送，且不得回显、写入日志或技能输出。SSH 失败时应查看 `message`（认证/拒绝/超时/解析分类）与 `error`（已脱敏的技术细节）。

执行流程：

```bash
# 本机 CLI（可选）：
# 管理操作需管理员 Token：`INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api <action> ...`
# （或 `inferbench api --token-file <600文件> <action> ...`；不要把 Token 直接写在命令行）
# 1) 检查控制面已发现的安装包，必要时上传 agent 角色 .tar.gz / installer 角色 .tar.gz / offline kit（<= 512 MiB）
inferbench api agent-packages
inferbench api upload-agent-package --file ./var/dist/inferbench-agent-x86_64-<date>.tar.gz
inferbench api upload-agent-package --file ./var/dist/inferbench-agent-aarch64-<date>.tar.gz
inferbench api agent-packages --arch x86_64

# 2) SSH 预检（密码从权限 600 文件读取，不进入命令行历史或日志；若已配置 SSH 密钥可省略密码）
inferbench api ssh-test --ssh-host <IP> --ssh-port 22 --ssh-user root --ssh-password-file ~/.ssh/ib_pass

# 3) 发起部署并防黑洞等待（<= 95s）
inferbench api deploy-agent \
  --node-id node-4 --host-ip <IP> --ssh-user root \
  --arch x86_64 --vendor hygon --card-count 8 \
  --target-control-url http://<CONTROL_REACHABLE_IP>:8800 \
  --ssh-password-file ~/.ssh/ib_pass --wait --max-wait 90

# 4) 如仍在运行，轮询部署任务；核验 installed 与 agent_verified
inferbench api deploy-status --deploy-id <deploy_id>

# 5) 最终以 /v1/nodes 为准核验上线
inferbench api nodes

# 任意 Agent 远程 HTTP 等价写法（管理操作带管理员 Token；下列只读 GET 可用个人 Token）：
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages?arch=x86_64"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/deploy-agent/<deploy_id>"
```

- 仅当 SSH 用户为 `root` 且未传 `--no-auto-install` 时自动执行远端安装；非 root 仅推送安装包并返回 `manual_install_command`。
- `installed=true` 但 `agent_verified=false` 表示已安装但代理端口暂未响应（检查服务启动或防火墙）。
- `--target-control-url` 必须填写目标节点可访问的控制面地址。若在控制面主机上直接执行 CLI 且 `INFERBENCH_CONTROL_URL=http://127.0.0.1:8800`，不传该参数会把远端 Agent 的 `control_url` 写成 `127.0.0.1`，导致节点只能连到自己而永远不会在控制面 `online`。
- 混合架构集群先分别上传 `x86_64` 与 `aarch64` 包；`--arch` 必须与目标节点 `uname -m` 一致（`arm64` 映射为 `aarch64`）。每个节点重复执行第 2–5 步，直到 `inferbench api nodes` 中所有目标节点均为 `online`。

## 4. 离线自举纳管（无 SSH 直连场景）

1. `INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api bootstrap --target-control-url http://<CONTROL_IP>:8800 --kit-tar <kit> --node-id <id> --host-ip <ip>`（管理员 Token，经环境变量）
2. 在目标算力机执行返回命令（自动解压至 `releases/<ver>`、切换 `current`、写入 `chmod 600 agent.env` 与 `chmod 640 dsh-client.env`、60s 健康检查与失败回滚）。

## 5. 在线核验、臂间缓存清理与租约保护

- **臂间独立清理缓存**（尊重独占租约互斥，遇活跃租约返回 `409 LeaseConflictError`）：
  - 服务级：`POST /v1/services/{service_id}/flush-cache` 或 `inferbench api flush-cache --service-id <id> [--load-mode local_agent] [--verify-metrics] [--cooldown-sec 15]`
  - 节点级：`POST /v1/nodes/{node_id}/flush-cache` 或 `inferbench api flush-cache --node-id <id> [--target-port 8000] [--load-mode local_agent]`

核验每个节点 `GET /v1/nodes` 返回字段（控制面本机 Agent 与所有远程节点都要逐条核对）：
- `status == "online"`（心跳超 `90s` 自动收敛为 `offline`）
- `protocol_version` 与控制面一致（`1.0`）
- `clock_skew_ms < 100`（超限会扭曲跨节点 TTFT/遥测对齐）
- `arch` 与节点实际架构一致，`agent_version` 为本次部署版本
- `capabilities.external_runners` 与 `capabilities.listening_ports` 符合预期

节点本机再执行 `inferbench doctor --strict` 与 `inferbench-service agent status`，确认 `dsh-client.env` 已生成且 Agent 服务运行中。

删除节点（管理员 Token）：`INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api delete-node --node-id <id>`；若节点持有活跃租约则返回 `409`，必须先等实验结束或由人工 `abort`。

节点列表公开返回 `active_lease`、`lease_holder` 与 `planned_by`；多人可同时规划同一节点，进入执行后规划占用自动清除并转为独占租约，租约记录实际执行者显示名。冲突信息包含占用者显示名、实验 ID 与到期时间，便于直接沟通或改选节点。

## 6. 强制红线

- **服务器无固定角色**：严禁根据节点名、历史注释或旧文档推断所承载模型，一律以实时 `nodes` / `models` / `topology-global` 为准。
- **零明文凭据**：每位使用者配置自己的 `INFERBENCH_TOKEN`；`INFERBENCH_CLUSTER_TOKEN` 仅用于管理员与 Control Plane → Node Agent 服务认证。严禁回显 Token、SSH 口令或私钥；Control Plane 以临时 `SSH_ASKPASS` 执行，不落 SQLite/SSE/响应。
- **租约冲突禁强抢**：遇 `409 LeaseConflictError` 先核查持锁显示名、`experiment_id`、`run_id` 与到期时间。

## 7. 参考速查

- SSH 部署状态机、包命名规则、鉴权头与租约看门狗细节：[references/ssh-deploy-and-leases.md](references/ssh-deploy-and-leases.md)
