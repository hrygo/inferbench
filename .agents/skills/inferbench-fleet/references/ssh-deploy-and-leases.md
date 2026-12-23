# SSH 部署状态机、安装包规范与租约机制

## 1. 鉴权与协议头

- Control Plane 用户鉴权：`X-Cluster-Token: ${INFERBENCH_TOKEN}` 或 `Authorization: Bearer ${INFERBENCH_TOKEN}`（每位使用者配置自己的个人 Token，控制面按 Token 解析显示名并恒定时间比对）。
- 管理员与 Control Plane → Node Agent 服务鉴权：`X-Cluster-Token: ${INFERBENCH_CLUSTER_TOKEN}`（不下发到普通用户）。
- Node Agent 额外要求：`X-Protocol-Version: 1.0`；不暴露通用 Shell 执行端点，仅白名单路由。
- 操作来源标识：`X-Actor: dsh_agent | human | scheduler`。

## 2. 安装包发现与上传规则

- 控制面按顺序扫描：`INFERBENCH_AGENT_PACKAGES_DIR`（支持 `:` 分隔多个目录；控制面安装器默认写入 `<install-root>/kits`）→ `<state_dir>/kits` → `/opt/inferbench/kits` → `dist/kits`；重复目录自动去重。
- `POST /v1/nodes/agent-packages/upload` 接收 raw body，上限 **512 MiB**，支持角色 `.tar.gz` 归档（本地兼容 `.run` 亦可），落盘至第一个搜索目录。
- 文件名需含 `inferbench` 且区分 `x86_64` / `aarch64`（缺失时自动补前缀）。
- 用角色 `.tar.gz` 安装控制面时，安装器把当前安装归档与同一目录每架构最新的 `inferbench-installer-<arch>-*.tar.gz`（缺失时回退 `inferbench-agent-<arch>-*.tar.gz`，本地兼容 `.run` 亦可）登记到 kits 目录：混合架构集群把两个架构的角色归档放在同一目录，解压控制面架构 installer 归档后以 `deploy/install-inferbench.sh --kit-tar <archive>` 安装，即可直接部署，无需手工上传。
- 目标架构缺包时，`deploy-agent` 的错误信息会列出已检测到的架构并提示上传 `inferbench-installer-<arch>-*.tar.gz`；显式 `package_path` 架构与目标节点不一致会被直接拒绝。

## 3. SSH 部署任务状态机

| 字段 | 取值 / 含义 |
|---|---|
| `status` | `running` / `pushed` / `installed` / `failed` |
| `phase` | 当前子阶段（如连接、推送、安装、注册探测） |
| `mode` | `push_and_install`（root 且自动安装）或 `push_only`（非 root 或 `--no-auto-install`） |
| `installed` | 远端安装脚本是否执行完成 |
| `agent_verified` | 控制面是否成功探测到 Agent 健康响应 |
| `manual_install_command` | `push_only` 模式下返回带 `sudo` 的手工安装命令 |

`deploy-agent` 的 `control_url` 优先取 `--target-control-url`，未传时回落到执行 CLI 的 `INFERBENCH_CONTROL_URL`。在控制面主机本地执行时该值通常是 `http://127.0.0.1:8800`，不能供远程节点使用；因此跨节点部署必须显式传入节点可达地址（如 `http://<CONTROL_REACHABLE_IP>:8800`）。角色 `.tar.gz` 路径先解出 `deploy/bootstrap-agent.sh`，再以 `--kit-tar <archive> --mode agent` 调用；本地兼容 `.run` 命令也固定追加 `--mode agent`，避免把统一主安装归档误装成第二个控制面。

## 4. 独占租约与看门狗

- 租约以 `node_id` 唯一：同一算力节点同时只允许一个实验阶段持有租约（冲突返回 HTTP `409 LeaseConflictError`）。
- 节点代理路由：`POST /v1/lease/{acquire|renew|release}`。
- 实验运行期间控制面按 `ttl_sec / 3` 周期续租；控制面失联或租约过期时，Agent `lease_watchdog` 自动终止孤儿压测进程组并释放锁。
- 租约未释放期间调用 `DELETE /v1/nodes/{node_id}` 会被 409 拒绝。
