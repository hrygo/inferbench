---
name: inferbench-fleet
description: InferBench 节点舰队与租约治理：通过 Control Plane HTTP API 执行节点纳管、Agent 种子包管理、SSH 预检与部署、自举命令、批量 OTA、心跳/时钟治理、S0 预检与删除；不负责实验设计、遥测曲线（转 `$inferbench-observability`）或离线分析。
---

# InferBench 节点舰队与租约治理（HTTP API 单真源）

负责控制面与常驻 `inferbench-agent` 之间的包管理、SSH 部署、注册、心跳、能力上报、协议协商与互斥租约生命周期。全部动作既可在 Web UI 执行，也可**完全通过 Control Plane HTTP API 执行**（统一以 `tool_contract.json` 为契约）。

> **远程执行（任意 Agent，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL`。查看节点、租约、S0 预检与模型探活使用**自己的个人 Token** `INFERBENCH_TOKEN`；节点注册/心跳、安装包上传、SSH 预检与部署、拓扑上报、自举命令、批量 OTA 和删除节点属于管理操作，必须使用**管理员个人 Token（`INFERBENCH_TOKEN` 且 `/v1/me` 返回 `is_admin=true`）或 `INFERBENCH_CLUSTER_TOKEN`**（普通 `user` 个人 Token 调用返回 `403`）。请求头带 `X-Cluster-Token: $TOKEN`（或 `Authorization: Bearer $TOKEN`）与 `X-Actor: dsh_agent`。先 `GET /v1/agent/manifest` 发现 skills 与契约。

## 1. 核心 HTTP API（单真源）

| 动作 | HTTP 端点 |
|---|---|
| 查询节点目录 / 手动注册（兜底） | `GET /v1/nodes` · `POST /v1/nodes/register` |
| 活体模型探活 / S0 只读摸底 | `GET /v1/nodes/{node_id}/models` · `POST /v1/nodes/{node_id}/preflight` |
| 生成单行自举命令 | `POST /v1/nodes/bootstrap-command` |
| 列出 / 上传 Agent 安装包 | `GET /v1/nodes/agent-packages` · `POST /v1/nodes/agent-packages/upload` |
| SSH 连通性预检 / 一键部署 / 状态 / 取消 | `POST /v1/nodes/ssh-test` · `POST /v1/nodes/deploy-agent` · `GET|POST .../deploy-agent/{deploy_id}[/cancel]` |
| 创建 / 查询 / 吊销节点注册码（24h） | `POST|GET /v1/nodes/enrollment-codes` · `DELETE /v1/nodes/enrollment-codes/{code_id}` |
| 删除节点（租约保护） | `DELETE /v1/nodes/{node_id}` |
| 版本漂移与批量 OTA 批次 | `GET /v1/nodes/upgrade-plan` · `POST|GET /v1/nodes/upgrade-rollouts` · `GET .../upgrade-rollouts/{rollout_id}` · `POST .../{action}` |

> 全部端点与请求体 schema 均直接读取包内 `tool_contract.json`，通过 `curl --data-binary @payload.json` 调用，避免凭据与复杂 JSON 进入命令行历史。

## 2. Canonical 完整 Agent 种子与上传契约

canonical `deploy-agent` 普通路径**不需要上传**：Control 的任一架构统一 installer 安装后，自动把内嵌另一架构的完整独立 Agent（`embedded`，原始字节与独立 Release 资产一致）预置到 `INFERBENCH_AGENT_PACKAGES_DIR`（默认 `<install-root>/kits`），并由 installer 完整 payload 现场导出本机架构完整 Agent 归档（`kit=inferbench-agent`、`role=agent`，版本号/日期与内嵌包一致）一并预置；两架构种子需同版本齐全。验证安装后直接请求 `GET /v1/nodes/agent-packages?arch=x86_64` 与 `?arch=aarch64` 均应列出完整包；任一缺失是种子/安装失败，不应假定可异构部署。

| 包 | 适用场景 | 备注 |
|---|---|---|
| `inferbench-agent-<arch>-<version>-<date>.tar.gz` | canonical **完整、独立自包含**节点 Agent；Control 自动预置的首选节点包，也可替换/轮换种子时显式上传 | manifest `kit=inferbench-agent, role=agent, arch=<arch>, installer_script=deploy/bootstrap-agent.sh`，runtime/pydeps/toolchains/11 Skills/离线分析完整；远程自动解出 `bootstrap-agent.sh` 并以 `--kit-tar <archive> --mode agent` 调用 |
| `inferbench-installer-<arch>-<version>-<date>.tar.gz` | 仅作为 Control 本机平台的 canonical 统一安装包（`all/control`）；其内嵌另一架构完整 Agent 由 Control 安装自动登记 | 不作为独立节点替换种子上传；`self` 完整归档随 Control 安装纳入种子；Control 与目标架构不同仍自动选另一架构完整 Agent 包；显式 `package_path` 架构不一致拒绝 |

`upload-agent-package` 只用于替换/轮换显式输入的**完整独立 Agent**（文件名含 `inferbench-agent-<arch>-<version>-<date>.tar.gz`、tar 可读、大小 <= 512 MiB）；本地兼容 `.run`/旧包不作为 canonical 发布路径。种子缺失/校验失败时安装严格非零，`INFERBENCH_REQUIRE_AGENT_BANK=0` 仅可作本地兼容调试，不得作为交付通过依据。

安装成功后目标节点由 `bootstrap-agent.sh` 写入 `<env-dir>/dsh-client.env`（`0640`，含控制面 URL、`INFERBENCH_SKILLS_DIR` 与个人 Token 提示，不含管理员 Token）；节点本机可直接运行 `inferbench doctor --strict` 与 `inferbench-service agent status` 验收。需要非 root 组读取时，在目标节点手工执行安装器并加 `--dsh-group <GROUP>`（`deploy-agent` API 不暴露该参数）。

## 3. SSH 一键纳管 SOP（无 UI，零明文密码）

> **逐节点安装边界**：控制面 `--mode all` 只启动控制面所在主机的本机 Agent；**每个远程算力节点都必须单独部署一次 Agent**。但 Control 已自动预置 x86_64 与 aarch64 完整 Agent 包；每个节点按实际 CPU 架构通过 `POST /v1/nodes/deploy-agent`（payload 传 `"arch": "x86_64"|"aarch64"`）逐个纳管，控制面通过节点架构自动选择种子库完整包。无需手工上传，也不能假定控制面安装会自动覆盖远程节点。

**凭据安全硬约束**：省略 `ssh_password` 时，Control Plane 使用自身默认 SSH 密钥/agent 登录（`PreferredAuthentications=publickey`、`BatchMode=yes`）；提供密码时优先尝试密钥认证，再回退 `password,keyboard-interactive`。直接调用 `POST /v1/nodes/ssh-test` 与 `POST /v1/nodes/deploy-agent` 时，可选的 `ssh_password` 字段必须放入临时 `0600` JSON 文件并通过 `--data-binary @file` 经 HTTPS 或受信内网发送，严禁写入命令行参数、日志、回显或技能输出；用完立即删除临时文件。SSH 失败时应查看 `message`（认证/拒绝/超时/解析分类）与 `error`（已脱敏的技术细节）。

执行流程（HTTP API 主路径；`--data-binary @payload.json` 避免凭据与引号进历史）：

```bash
# 1) 验证 Control 已预置 x86_64 与 aarch64 完整 Agent 种子（无需上传）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages?arch=x86_64"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/agent-packages?arch=aarch64"

# 2) SSH 预检（管理 Token；密钥免密时可省略 ssh_password）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" --data-binary @ssh_test.json \
  "$INFERBENCH_CONTROL_URL/v1/nodes/ssh-test"

# 3) 发起部署（payload 必含 node_id, host_ip, ssh_user, arch, control_url）并短轮询（<= 95s）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Content-Type: application/json" --data-binary @deploy_agent.json \
  "$INFERBENCH_CONTROL_URL/v1/nodes/deploy-agent"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/deploy-agent/<deploy_id>"

# 4) 最终以 /v1/nodes 核验 status=online 与 agent_verified=true
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes"
```

- 仅当 SSH 用户为 `root` 且未传 `auto_install: false` 时自动执行远端安装；非 root 仅推送安装包并返回 `manual_install_command`。
- 在途部署支持取消：`POST /v1/nodes/deploy-agent/{deploy_id}/cancel`（管理员 Token，终态收敛为 `cancelled`）。
- `installed=true` 但 `agent_verified=false` 表示已安装但代理端口暂未响应（检查服务启动或防火墙）。
- `control_url` 必须填写目标节点可访问的控制面地址。若在控制面主机上直接调用且 `INFERBENCH_CONTROL_URL=http://127.0.0.1:8800`，误填 `127.0.0.1` 会导致远端 Agent 只能连到自己而永远不会在控制面 `online`。
- 混合架构集群由任一架构 Control installer 自动预置 `x86_64` 与 `aarch64` 完整包，无需先分别上传；`arch` 必须与目标节点 `uname -m` 一致（`arm64` 映射为 `aarch64`）。每个节点重复执行第 2–4 步，核对 `package_name == inferbench-agent-<target_arch>-*` 且 `agent_verified=true`，直到 `GET /v1/nodes` 中所有目标节点均为 `online`、其本机 `doctor --strict` PASS。

## 4. 离线自举纳管（无 SSH 直连场景）

- **推荐：24h 一次性/限量节点注册码（免分发管理员集群 Token）**：
  1. 使用管理员 Token 调用 `POST /v1/nodes/enrollment-codes`（`ttl_hours: 1..72`、`max_uses: 1..100`、`note`）签发 `enroll_code`（明文仅返回一次，可用 `GET` / `DELETE /v1/nodes/enrollment-codes/{code_id}` 审计或吊销）。
  2. 调用 `POST /v1/nodes/bootstrap-command`（JSON body 含 `control_url`、`kit_tar`、`enroll_code`、`download_from_control: true`、`node_id`、`host_ip`），在目标节点执行返回命令；节点凭注册码完成 `/v1/nodes/enroll` 握手并领取每节点独立绑定 Token，无需接触管理员集群 Token。
- **传统兜底（管理员集群 Token）**：
  1. 使用管理员 Token 调用 `POST /v1/nodes/bootstrap-command`（JSON body 含 `control_url`、`kit_tar`、`node_id`、`host_ip`）。
  2. 在目标算力机执行返回命令（自动解压至 `releases/<ver>`、切换 `current`、写入 `chmod 600 agent.env` 与 `chmod 640 dsh-client.env`、60s 健康检查与失败回滚）。
  3. 返回的命令带 `--token-stdin`：在目标节点执行后会提示粘贴管理员 Token（不回显；即控制面 `control.env` 的 `INFERBENCH_CLUSTER_TOKEN`，非个人令牌），直接粘贴即可，**无需手工创建 token 文件**，token 只经 stdin 传入。自动化脚本仍可用 `--token-stdin` 管道或 `--token-file <PATH>`；不要用 `--token` 把明文放进命令行历史或日志。

## 5. 存量 Agent 批量 OTA（免 SSH 原生单通道）

面向已安装并在线纳管的 Node Agent，Control Plane 提供版本漂移扫描与批量滚动 OTA，无需逐台 SSH 也没有任何 SSH 密码输入。`upgrade-plan` 及全部升级批次接口使用管理员 Token；`POST /v1/nodes/upgrade-rollouts` 还必须带 `X-Actor` 与 `Idempotency-Key`（同键同载荷幂等返回既有批次，不同载荷返回 `409 IDEMPOTENCY_CONFLICT`）。

```bash
# 1) 只读扫描：packages 摘要与 nodes 分类（eligible / up_to_date / ahead / co_located / offline / blocked + busy）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-plan"

# 2) 向用户展示计划与批次参数并获确认后创建批次（默认金丝雀先升 1 台 + 并发 2 + 跳过忙节点 + 遇错暂停）
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  -H "Idempotency-Key: ota-$(date +%s)" -H "Content-Type: application/json" \
  -d '{"all_outdated":true,"canary_first":true,"max_concurrency":2,"busy_policy":"skip","failure_threshold":1}' \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts"

# 3) 查询与短轮询批次（<= 95s）
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts/<rollout_id>"
curl -fsS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts?limit=20"

# 4) 按状态干预：pause / resume / cancel / retry-failed
curl -fsS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
  "$INFERBENCH_CONTROL_URL/v1/nodes/upgrade-rollouts/<rollout_id>/retry-failed"
```

- **核心语义**：`upgrade-plan` 将节点分为 `eligible` / `up_to_date` / `ahead` / `co_located` / `offline` / `blocked`；`skip` 跳过忙节点、`drain_wait` 通过 CAS 排空锁拒新规划并等租约自然释放（禁止中断在途压测）；`canary_first` 首台成功才放开并发，失败立即 `paused`。`co_located` 同宿节点随控制面升级（不可独立 OTA）。
- **状态机与验收**：以 `GET /v1/nodes` 的 `status=online` 且 `agent_version==target_version` 为准；完整分类、熔断、幂等键与 Web UI 看板说明见 [references/ssh-deploy-and-leases.md](references/ssh-deploy-and-leases.md)。

## 6. 在线核验与租约保护

- **臂间缓存清理入口**：手工 `POST /v1/services/{service_id}/flush-cache` 与 `POST /v1/nodes/{node_id}/flush-cache` 开放个人 Token，统一归属 `$inferbench-operator`；执行期间自动持有短独占租约（遇活跃运行返回 `409` `ErrorEnvelope`）。

核验每个节点 `GET /v1/nodes` 返回字段（控制面本机 Agent 与所有远程节点都要逐条核对）：
- `status == "online"`（心跳超 `90s` 自动收敛为 `offline`）
- `protocol_version` 与控制面一致（`1.0`）
- `clock_skew_ms < 100`（超限会扭曲跨节点 TTFT/遥测对齐）
- `arch` 与节点实际架构一致，`agent_version` 为本次部署版本
- `capabilities.external_runners` 与 `capabilities.listening_ports` 符合预期

节点本机再执行 `inferbench doctor --strict` 与 `inferbench-service agent status`，确认 `dsh-client.env` 已生成且 Agent 服务运行中。

删除节点（管理员 Token）：`curl -fsS -X DELETE -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" "$INFERBENCH_CONTROL_URL/v1/nodes/<id>"`；若节点持有活跃租约则返回 `409`，必须先等实验结束或由人工 `abort`。

节点列表公开返回 `active_lease`、`lease_holder` 与 `planned_by`；多人可同时规划同一节点，进入执行后规划占用自动清除并转为独占租约，租约记录实际执行者显示名。冲突信息包含占用者显示名、实验 ID 与到期时间，便于直接沟通或改选节点。

## 7. 强制红线

- **服务器无固定角色**：严禁根据节点名、历史注释或旧文档推断所承载模型，一律以实时 `nodes` / `models` / `topology-global` 为准。
- **零明文凭据**：每位使用者配置自己的 `INFERBENCH_TOKEN`；`INFERBENCH_CLUSTER_TOKEN` 仅用于管理员与 Control Plane → Node Agent 服务认证。严禁回显 Token、SSH 口令或私钥；Control Plane 以临时 `SSH_ASKPASS` 执行，不落 SQLite/SSE/响应。
- **租约冲突禁强抢**：遇 `409 LeaseConflictError` 先核查持锁显示名、`experiment_id`、`run_id` 与到期时间。

## 8. 参考速查

- SSH 部署状态机、包命名规则、鉴权头与租约看门狗细节：[references/ssh-deploy-and-leases.md](references/ssh-deploy-and-leases.md)
