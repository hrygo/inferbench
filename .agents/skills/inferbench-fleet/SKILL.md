---
name: inferbench-fleet
description: 管理 InferBench 算力节点纳管、自举接入、健康心跳、时钟漂移与独占租约治理（Hygon BW1100 / Ascend 910B3）。在新增服务器、生成 bootstrap-agent.sh 命令、排查节点离线/时钟漂移/租约冲突或核验控制面鉴权与协议版本时使用；不负责实验矩阵设计或离线分析。
---

# InferBench 节点舰队与租约治理

负责控制面与常驻 `inferbench-agent` 之间的注册、心跳、能力上报、协议协商与互斥租约生命周期，是 `inferbench-operator` 在规划实验前的**前置健康门禁**。

节点代理使用独立发行包的 `agent` extra：`python -m pip install -e "./inferbench[agent]"`；生产节点通过离线 kit 的 `bootstrap-agent.sh` 部署。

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

## 强制红线

- **服务器无固定角色**：严禁依据 env 注释、历史文档或节点名推断承载模型；所有角色与端口以实时 `GET /v1/nodes` 或最新 S0 采集为准。
- **零明文凭据回显**：汇报命令或排障输出时不得暴露真实 `INFERBENCH_CLUSTER_TOKEN`、SSH 密码或私钥。
- **租约冲突禁强抢**：遇 `409 LeaseConflictError` 时先核查持有该租约的 `run_id` 与实验状态，严禁直接绕过租约发起并发压测。
