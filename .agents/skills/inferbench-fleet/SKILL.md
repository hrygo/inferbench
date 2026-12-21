---
name: inferbench-fleet
description: 管理 InferBench 算力节点纳管、自举接入、健康心跳、时钟漂移与独占租约治理（Hygon BW1100 / Ascend 910B3）。在新增服务器、生成 bootstrap-agent.sh 命令、排查节点离线/时钟漂移/租约冲突或核验控制面鉴权与协议版本时使用；不负责实验矩阵设计或离线分析。
---

# InferBench 节点舰队与租约治理

负责控制面与常驻 `inferbench-agent` 之间的注册、心跳、能力上报、协议协商与互斥租约生命周期，是 `inferbench-operator` 在规划实验前的**前置健康门禁**。

节点代理使用独立发行包的 `agent` extra：`python -m pip install -e ".[agent]"`；生产节点通过离线 kit 的 `bootstrap-agent.sh` 部署。

## 核心接口与 CLI

| 动作 | HTTP 端点 | CLI（优先走 HTTP 客户端） |
|---|---|---|
| 控制面一键体检 | `GET /v1/health` + `/v1/nodes` | `inferbench doctor`（自动读取 `/etc/inferbench/dsh-client.env`） |
| 控制面健康检查 | `GET /v1/health` | `inferbench api health` |
| 查询节点目录 | `GET /v1/nodes` | `inferbench api nodes`（心跳超 90s 自动标为 `offline`） |
| 活体模型探活 | `GET /v1/nodes/{node_id}/models` | `inferbench api models --node-id <node_id>` |
| 触发 S0 只读摸底 | `POST /v1/nodes/{node_id}/preflight` | `inferbench api preflight --node-id <node_id>` |
| 生成单行自举命令 | `POST /v1/nodes/bootstrap-command` | `inferbench api bootstrap --kit-tar <tar> --node-id <id> --host-ip <ip>` |
| 注册节点 / 心跳 | `POST /v1/nodes/register`、`POST /v1/nodes/{node_id}/heartbeat` | 由 `inferbench-agent` 启动后自动上报（应急可用 `inferbench api register-node --node-json <file>`） |
| 列出 Agent 安装包 | `GET /v1/nodes/agent-packages?arch=<arch>` | Web UI 节点部署面板（无 `inferbench api` 子命令） |
| 上传 Agent 安装包 | `POST /v1/nodes/agent-packages/upload?filename=<name>`（raw body，≤512 MiB） | Web UI 节点部署面板 |
| SSH 连通性预检 | `POST /v1/nodes/ssh-test` | Web UI 节点部署面板 |
| 发起 SSH 一键部署 | `POST /v1/nodes/deploy-agent` | Web UI 节点部署面板 |
| 轮询部署任务 | `GET /v1/nodes/deploy-agent/{deploy_id}` | Web UI 节点部署面板 |
| 删除节点 | `DELETE /v1/nodes/{node_id}`（有活跃租约时 409） | HTTP / Web UI |

## 鉴权与协议约束

- **统一鉴权头**：`X-Cluster-Token: ${INFERBENCH_CLUSTER_TOKEN}`（服务端使用恒定时间比对，CLI 自动加载客户端 env 文件）。
- **节点代理额外要求**：`X-Protocol-Version: 1.0`；仅暴露白名单端点，不提供通用 Shell 执行接口。
- **操作来源标识**：调用控制面时携带 `X-Actor`（如 `dsh_agent`）。

## 节点纳管与扩容 SOP

1. **生成自解压单行自举命令**：调用 `POST /v1/nodes/bootstrap-command` 指定 `control_url`、架构对应的离线包名（`x86_64` 用于 Hygon，`aarch64` 用于 Ascend）及可选 `node_id` / `host_ip` / `vendor` / `port`。
2. **目标机执行自举**：返回命令内置 `tar -xzf <kit_tar> deploy/bootstrap-agent.sh && bash deploy/bootstrap-agent.sh ...`，自动部署至 `releases/<ver>` 并原子切换 `current` 软链、写入 `chmod 600 /etc/inferbench/agent.env`、注册 `inferbench-agent` systemd 单元并执行 60s 健康检查（失败自动回滚）。
3. **核验注册与能力**：调用 `GET /v1/nodes` 确认以下字段：
   - `status == "online"`（若节点心跳超时 `> 90s`，控制面会自动将其状态收敛为 `offline`）
   - `protocol_version` 与控制面一致
   - `clock_skew_ms` 在阈值内（建议 `< 100 ms`，超限会导致跨节点 TTFT/遥测对齐失真）
   - `capabilities.external_runners` 与 `capabilities.listening_ports` 符合预期
4. **验证互斥租约**：节点代理通过 `POST /v1/lease/{acquire|renew|release}` 管理独占租约；实验期间控制面自动周期续期（`ttl_sec / 3`），失联或租约过期时代理看门狗会终止孤儿压测进程组。

## SSH 一键纳管（Web UI 节点部署面板）

控制机需有系统 `ssh` / `scp` 可执行文件。Control Plane 以临时 `SSH_ASKPASS` 方式传口令（口令不出现在 argv、SQLite、SSE 事件或 HTTP 响应）；汇报与排障时**不得回显 SSH 口令或集群 Token**。该组接口只有 HTTP / Web UI 入口，不走 `inferbench api`。

1. **入驻 Agent 安装包**：`GET /v1/nodes/agent-packages` 扫描 `INFERBENCH_AGENT_PACKAGES_DIR`、`<state_dir>/kits`、`/opt/inferbench/kits`、`dist/kits`；也可在 Web UI 上传 `.run` 或 `.tar.gz`（≤512 MiB，文件名需能区分 `x86_64` / `aarch64` 且含 `inferbench`，否则自动补前缀）。上传落到第一个搜索目录。
2. **SSH 预检**：`POST /v1/nodes/ssh-test` 传入 `ssh_host`、`ssh_port`、`ssh_user`、`ssh_password`，返回 `ok`、`is_root`、`arch`、`hostname`。
3. **发起部署**：`POST /v1/nodes/deploy-agent`。必填 `node_id`、`host_ip`、`ssh_user`、`ssh_password`、`control_url`；可选 `ssh_host`（默认 `host_ip`）、`ssh_port`（22）、`agent_port`（8810）、`arch`（`x86_64`）、`vendor`（`hygon`）、`card_count`（8）、`package_path`、`remote_dir`（`/tmp/inferbench-deploy`）、`auto_install`（true）。
4. **轮询部署任务**：`GET /v1/nodes/deploy-agent/{deploy_id}` 的 `status` 为 `running | pushed | installed | failed`，同时有 `phase`、`installed`、`agent_verified`、`mode`（`push_and_install` 或 `push_only`）与 `manual_install_command`。
   - 仅当 SSH 用户为 `root` 且 `auto_install=true` 才在远端自动安装；非 root 只推送，返回带 sudo 的 `manual_install_command` 交给运维执行。
   - 安装成功后控制面自动注册节点并探测 Agent 健康状态。`installed=true` 但 `agent_verified=false` 表示已执行安装但端口暂未响应（等待启动或核查防火墙）；部署接口返回 200 不等于节点已 `online`。
5. **仍然要核验节点**：部署完成后按上面的第 3 步核对 `status == online`、`clock_skew_ms < 100`、`capabilities` 与租约。
6. **删除节点**：`DELETE /v1/nodes/{node_id}`；节点持有活跃租约时返回 409，先等租约释放或结束实验，严禁绕过租约保护。

节点代理另有鉴权遥测接口：`GET /v1/telemetry/history|status`、`POST /v1/telemetry/sampler/start|stop`（时间窗口查询的有界环形缓冲区：硬件传感器、NIC 错误、引擎 KV 指标、脱敏进程指纹）。

## 强制红线

- **服务器无固定角色**：严禁依据 env 注释、历史文档或节点名推断承载模型；所有角色与端口以实时 `GET /v1/nodes` 或最新 S0 采集为准。
- **零明文凭据回显**：汇报命令或排障输出时不得暴露真实 `INFERBENCH_CLUSTER_TOKEN`、SSH 密码或私钥。
- **租约冲突禁强抢**：遇 `409 LeaseConflictError` 时先核查持有该租约的 `run_id` 与实验状态，严禁直接绕过租约发起并发压测。
