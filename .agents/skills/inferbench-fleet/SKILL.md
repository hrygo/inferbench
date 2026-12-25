---
name: inferbench-fleet
description: 管理 InferBench 算力节点纳管、Agent 安装包上传、SSH 连通预检、一键部署、自举命令生成、版本漂移扫描与免 SSH 原生批量 OTA（金丝雀/受控并发/失败熔断）、心跳与时钟漂移治理、S0 预检、活体模型探活、独占租约与节点删除（Hygon BW1100 / Ascend 910B3）。支持 100% 脱离 Web UI 通过 Control Plane HTTP API（`inferbench api` 可选）完成全部节点操作；不负责实验矩阵设计、实时遥测曲线（转 $inferbench-observability）或离线分析。
---

# InferBench 节点舰队与租约治理（HTTP API 并行，CLI 可选）

负责控制面与常驻 `inferbench-agent` 之间的包管理、SSH 部署、注册、心跳、能力上报、协议协商与互斥租约生命周期。全部动作既可在 Web UI 执行，也可**完全通过 Control Plane HTTP API 执行**（本机已安装 CLI 时 `inferbench api` 是等价快捷方式）。

> **远程执行（任意 Agent，无需本机 CLI）**：配置 `INFERBENCH_CONTROL_URL`。查看节点、租约、S0 预检与模型探活使用**自己的个人 Token** `INFERBENCH_TOKEN`；节点注册/心跳、安装包上传、SSH 预检与部署、拓扑上报、自举命令、批量 OTA 和删除节点属于管理操作，必须使用**管理员个人 Token（`INFERBENCH_TOKEN` 且 `/v1/me` 返回 `is_admin=true`）或 `INFERBENCH_CLUSTER_TOKEN`**（普通 `user` 个人 Token 调用返回 `403`）。请求头带 `X-Cluster-Token: $TOKEN`（或 `Authorization: Bearer $TOKEN`）与 `X-Actor: dsh_agent`。先 `GET /v1/agent/manifest` 发现 skills 与契约；下文 `inferbench api ...` 仅为本地 CLI 等价快捷方式。

## 1. 核心接口与 CLI 完整映射

| 动作 | HTTP 端点 | CLI（`inferbench api`，可选） |
|---|---|---|
| 查询节点目录 | `GET /v1/nodes` | `inferbench api nodes` |
| 手动注册节点（兜底） | `POST /v1/nodes/register` | `inferbench api register-node --node-json <file>` |
| 调整节点显示字段（不触发重装） | `PATCH /v1/nodes/{node_id}` | `inferbench api update-node --node-id <id> [--display-name <name>] [--description <desc>]` |
| 活体模型探活 | `GET /v1/nodes/{node_id}/models` | `inferbench api models --node-id <id> [--ports 8000,8001]` |
| 触发 S0 只读摸底 | `POST /v1/nodes/{node_id}/preflight` | `inferbench api preflight --node-id <id>` |
| 生成单行自举命令 | `POST /v1/nodes/bootstrap-command` | `inferbench api bootstrap --kit-tar <tar> --node-id <id> --host-ip <ip>` |
| 列出 Agent 安装包 | `GET /v1/nodes/agent-packages` | `inferbench api agent-packages [--arch x86_64\|aarch64]` |
| 上传 Agent 安装包 | `POST /v1/nodes/agent-packages/upload` | `inferbench api upload-agent-package --file <path> [--filename <name>]` |
| SSH 连通性预检 | `POST /v1/nodes/ssh-test` | `inferbench api ssh-test --ssh-host <h> --ssh-user <u>` |
| 发起 SSH 一键部署 | `POST /v1/nodes/deploy-agent` | `inferbench api deploy-agent --node-id <id> --host-ip <ip> --ssh-user <u> --wait` |
| 查询部署任务状态 | `GET /v1/nodes/deploy-agent/{deploy_id}` | `inferbench api deploy-status --deploy-id <did>` |
| 取消进行中的部署任务 | `POST /v1/nodes/deploy-agent/{deploy_id}/cancel` | `inferbench api deploy-cancel --deploy-id <did>` |
| 创建/查询/吊销节点注册码 | `POST\|GET /v1/nodes/enrollment-codes` · `DELETE /v1/nodes/enrollment-codes/{code_id}` | `inferbench api create-enrollment-code` / `enrollment-codes` / `revoke-enrollment-code --code-id <cid>` |
| 删除节点（租约保护） | `DELETE /v1/nodes/{node_id}` | `inferbench api delete-node --node-id <id>` |
| 查看版本漂移与升级计划 | `GET /v1/nodes/upgrade-plan` | `inferbench api upgrade-plan [--target-version <ver>] [--allow-downgrade]` |
| 发起批量 OTA 批次 | `POST /v1/nodes/upgrade-rollouts` | `inferbench api upgrade-agents --all-outdated --canary-first --max-concurrency 2 [--busy-policy skip\|drain_wait] [--wait]` |
| 列出升级批次 | `GET /v1/nodes/upgrade-rollouts` | `inferbench api list-upgrade-rollouts [--limit N] [--offset N]` |
| 查询批次详情 | `GET /v1/nodes/upgrade-rollouts/{rollout_id}` | `inferbench api get-upgrade-rollout --rollout-id <id> [--wait]` |
| 干预批次 | `POST /v1/nodes/upgrade-rollouts/{rollout_id}/{action}` | `inferbench api upgrade-rollout-action --rollout-id <id> --action pause\|resume\|cancel\|retry-failed` |

## 2. Canonical 完整 Agent 种子与上传契约

canonical `deploy-agent` 普通路径**不需要上传**：Control 的任一架构统一 installer 安装后，自动把本机架构完整归档（`self`）及内嵌另一架构的完整独立 Agent（`embedded`，原始字节与独立 Release 资产一致）预置到 `INFERBENCH_AGENT_PACKAGES_DIR`（默认 `<install-root>/kits`）。验证安装后直接 `inferbench api agent-packages --arch x86_64` 与 `--arch aarch64` 均应列出完整包；任一缺失是种子/安装失败，不应假定可异构部署。

| 包 | 适用场景 | 备注 |
|---|---|---|
| `inferbench-agent-<arch>-<version>-<date>.tar.gz` | canonical **完整、独立自包含**节点 Agent；Control 自动预置的首选节点包，也可替换/轮换种子时显式上传 | manifest `kit=inferbench-agent, role=agent, arch=<arch>, installer_script=deploy/bootstrap-agent.sh`，runtime/pydeps/toolchains/11 Skills/离线分析完整；远程自动解出 `bootstrap-agent.sh` 并以 `--kit-tar <archive> --mode agent` 调用 |
| `inferbench-installer-<arch>-<version>-<date>.tar.gz` | 仅作为 Control 本机平台的 canonical 统一安装包（`all/control`）；其内嵌另一架构完整 Agent 由 Control 安装自动登记 | 不作为独立节点替换种子上传；`self` 完整归档随 Control 安装纳入种子；Control 与目标架构不同仍自动选另一架构完整 Agent 包；显式 `package_path` 架构不一致拒绝 |

`upload-agent-package` 只用于替换/轮换显式输入的**完整独立 Agent**（文件名含 `inferbench-agent-<arch>-<version>-<date>.tar.gz`、tar 可读、大小 <= 512 MiB）；本地兼容 `.run`/旧包不作为 canonical 发布路径。种子缺失/校验失败时安装严格非零，`INFERBENCH_REQUIRE_AGENT_BANK=0` 仅可作本地兼容调试，不得作为交付通过依据。

安装成功后目标节点由 `bootstrap-agent.sh` 写入 `<env-dir>/dsh-client.env`（`0640`，含控制面 URL、`INFERBENCH_SKILLS_DIR` 与个人 Token 提示，不含管理员 Token）；节点本机可直接运行 `inferbench doctor --strict` 与 `inferbench-service agent status` 验收。需要非 root 组读取时，在目标节点手工执行安装器并加 `--dsh-group <GROUP>`（`deploy-agent` API 不暴露该参数）。

## 3. SSH 一键纳管 SOP（无 UI，零明文密码）

> **逐节点安装边界**：控制面 `--mode all` 只启动控制面所在主机的本机 Agent；**每个远程算力节点都必须单独部署一次 Agent**。但 Control 已自动预置 x86_64 与 aarch64 完整 Agent 包；每个节点按实际 CPU 架构通过 `deploy-agent --arch x86_64|aarch64` 逐个纳管，控制面通过节点架构自动选择种子库完整包。无需手工上传，也不能假定控制面安装会自动覆盖远程节点。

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
# 1) 验证 canonical installer 已自动预置两个架构的完整 Agent（无需上传）
inferbench api agent-packages --arch x86_64
inferbench api agent-packages --arch aarch64
# 仅在替换/轮换种子时显式上传对应架构完整独立 Agent（<= 512 MiB）：
# inferbench api upload-agent-package --file ./inferbench-agent-aarch64-<version>-<date>.tar.gz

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
- 混合架构集群由任一架构 Control installer 自动预置 `x86_64` 与 `aarch64` 完整包，无需先分别上传；`--arch` 必须与目标节点 `uname -m` 一致（`arm64` 映射为 `aarch64`）。每个节点重复执行第 2–5 步，核对 `deploy-status.package_name == inferbench-agent-<target_arch>-*` 且 `agent_verified=true`，直到 `inferbench api nodes` 中所有目标节点均为 `online`、其本机 `doctor --strict` PASS。

## 4. 离线自举纳管（无 SSH 直连场景）

1. `INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api bootstrap --target-control-url http://<CONTROL_IP>:8800 --kit-tar <kit> --node-id <id> --host-ip <ip>`（管理员 Token，经环境变量）
2. 在目标算力机执行返回命令（自动解压至 `releases/<ver>`、切换 `current`、写入 `chmod 600 agent.env` 与 `chmod 640 dsh-client.env`、60s 健康检查与失败回滚）。
3. 返回的命令带 `--token-stdin`：在目标节点执行后会提示粘贴管理员 Token（不回显；即控制面 `control.env` 的 `INFERBENCH_CLUSTER_TOKEN`，非个人令牌），直接粘贴即可，**无需手工创建 token 文件**，token 只经 stdin 传入。自动化脚本仍可用 `--token-stdin` 管道或 `--token-file <PATH>`；不要用 `--token` 把明文放进命令行历史或日志。

## 5. 存量 Agent 批量 OTA（免 SSH 原生单通道，v1.6.0+）

面向已安装并在线纳管的 `v1.6.0+` Node Agent，Control Plane 提供版本漂移扫描与批量滚动 OTA，无需逐台 SSH 也没有任何 SSH 密码输入。`upgrade-plan` 及全部升级批次接口使用管理员 Token；`POST /v1/nodes/upgrade-rollouts` 还必须带 `X-Actor` 与 `Idempotency-Key`（同键同载荷幂等返回既有批次，不同载荷返回 `409 IDEMPOTENCY_CONFLICT`）。

```bash
# 1) 只读扫描：packages 摘要与 nodes 分类（eligible / up_to_date / ahead / co_located / offline / blocked + busy）
inferbench api upgrade-plan

# 2) 向用户展示计划与批次参数并获确认后创建批次（默认金丝雀先升 1 台 + 并发 2 + 跳过忙节点 + 遇错暂停）
inferbench api upgrade-agents --all-outdated --canary-first --max-concurrency 2 \
  --busy-policy skip --failure-threshold 1
# 也可指定 --node-id <id>（可重复）或 --busy-policy drain_wait --drain-timeout-sec 1800

# 3) 轮询批次（单次 --wait <= 95s；partial_failed / cancelled 时退出码 1）
inferbench api get-upgrade-rollout --rollout-id upg_<id> --wait
inferbench api list-upgrade-rollouts --limit 20

# 4) 按状态干预：pause / resume / cancel / retry-failed
inferbench api upgrade-rollout-action --rollout-id upg_<id> --action retry-failed
```

- **节点分类**：`eligible` 为在线、非同宿、版本落后且目标架构存在匹配 canonical 完整 Agent 包；`up_to_date` / `ahead` 默认不选（`ahead` 仅 `allow_downgrade=true` 可显式选中）；`co_located` 随控制面原子升级、不纳入独立 OTA；`offline` 需上线后重试或走既有单机 SSH 部署；`blocked` 为缺少匹配目标版本完整包的架构。
- **租约与排空**：`skip`（默认）跳过持有活跃租约或运行中压测的节点；`drain_wait` 通过 CAS 排空锁拒绝新实验规划（`409 NodeDrainingError`），等待活跃租约自然释放，超时转 `skipped`（不计入失败熔断）。无强抢租约开关，禁止用 OTA 中断在途压测。
- **滚动与熔断**：`canary_first` 首台 `succeeded` 后才放开并发（`max_concurrency` 1..8）；金丝雀 `skipped` 自动顺延下一台；金丝雀 `failed`/`rolled_back` 无论 `failure_threshold` 为何立即 `paused`（`canary_failed`）。`failure_threshold` 仅统计 `failed`+`rolled_back` 且只对 `running` 生效，不覆盖 `cancelling`；`cancel` 进入 `cancelling`，在途任务收敛后转 `cancelled`；`retry-failed` 轮换新 `upgrade_id` 并递增 `attempt_count`。
- **同宿与离线边界**：同宿控制面节点（`is_control_host=true` / `co_located`）直接调用 `/v1/self-upgrade` 会返回 `409 CO_LOCATED_CONTROL_HOST`，只能随控制面安装器升级；离线节点无法 OTA，待上线后重试或复用既有单机 `deploy-agent` / `bootstrap` 入口。
- **Web UI**：「节点管理」顶部版本漂移横幅（`控制面 v<ver> · N/M 台节点可一键升级`）与「一键批量更新 Agent」两阶段确认弹窗（按「可一键 OTA / 当前实验中 / 离线·阻塞 / 同宿随控制面同步」分组，无 SSH 密码输入框）；进度看板经 SSE 刷新阶段、尝试次数与脱敏日志，并提供暂停/继续/重试失败/取消。
- **验收依据**：以 `inferbench api nodes` 的 `status=online` 与 `agent_version==target_version` 为准；`GET /v1/self-upgrade/status` 返回 Agent 侧 `state.json`（`status`、`error_code`、`rolled_back`、脱敏 `output_tail` ≤ 4096B）。控制面重启会自动收敛中间态，Agent 下载/安装中重启也会收敛为显式失败或成功。

## 6. 在线核验与租约保护

核验每个节点 `GET /v1/nodes` 返回字段（控制面本机 Agent 与所有远程节点都要逐条核对）：
- `status == "online"`（心跳超 `90s` 自动收敛为 `offline`）
- `protocol_version` 与控制面一致（`1.0`）
- `clock_skew_ms < 100`（超限会扭曲跨节点 TTFT/遥测对齐）
- `arch` 与节点实际架构一致，`agent_version` 为本次部署版本
- `capabilities.external_runners` 与 `capabilities.listening_ports` 符合预期

节点本机再执行 `inferbench doctor --strict` 与 `inferbench-service agent status`，确认 `dsh-client.env` 已生成且 Agent 服务运行中。

删除节点（管理员 Token）：`INFERBENCH_TOKEN="$INFERBENCH_CLUSTER_TOKEN" inferbench api delete-node --node-id <id>`；若节点持有活跃租约则返回 `409`，必须先等实验结束或由人工 `abort`。

节点列表公开返回 `active_lease`、`lease_holder` 与 `planned_by`；多人可同时规划同一节点，进入执行后规划占用自动清除并转为独占租约，租约记录实际执行者显示名。冲突信息包含占用者显示名、实验 ID 与到期时间，便于直接沟通或改选节点。

## 7. 强制红线

- **服务器无固定角色**：严禁根据节点名、历史注释或旧文档推断所承载模型，一律以实时 `nodes` / `models` / `topology-global` 为准。
- **零明文凭据**：每位使用者配置自己的 `INFERBENCH_TOKEN`；`INFERBENCH_CLUSTER_TOKEN` 仅用于管理员与 Control Plane → Node Agent 服务认证。严禁回显 Token、SSH 口令或私钥；Control Plane 以临时 `SSH_ASKPASS` 执行，不落 SQLite/SSE/响应。
- **租约冲突禁强抢**：遇 `409 LeaseConflictError` 先核查持锁显示名、`experiment_id`、`run_id` 与到期时间。

## 8. 参考速查

- SSH 部署状态机、包命名规则、鉴权头与租约看门狗细节：[references/ssh-deploy-and-leases.md](references/ssh-deploy-and-leases.md)
