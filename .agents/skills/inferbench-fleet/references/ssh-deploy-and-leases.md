# SSH 部署状态机、安装包规范与租约机制

## 1. 鉴权与协议头

- Control Plane 用户鉴权：`X-Cluster-Token: ${INFERBENCH_TOKEN}` 或 `Authorization: Bearer ${INFERBENCH_TOKEN}`（每位使用者配置自己的个人 Token，控制面按 Token 解析显示名并恒定时间比对）。
- 管理员与 Control Plane → Node Agent 服务鉴权：`X-Cluster-Token: ${INFERBENCH_CLUSTER_TOKEN}`（不下发到普通用户）。
- Node Agent 额外要求：`X-Protocol-Version: 1.0`；不暴露通用 Shell 执行端点，仅白名单路由。
- 操作来源标识：`X-Actor: dsh_agent | human | scheduler`。

## 2. 安装包发现与上传规则

- 控制面按顺序扫描：`INFERBENCH_AGENT_PACKAGES_DIR`（支持 `:` 分隔多个目录；控制面安装器默认写入 `<install-root>/kits`）→ `<state_dir>/kits` → `/opt/inferbench/kits` → `dist/kits`；重复目录自动去重。
- **安装自动预置**：任一架构 canonical Control installer（`--mode all/control`）验证 `agent-packages/SHA256SUMS` 后，把本机架构完整归档与本机 manifest `agent_packages` 所声明的另一架构内嵌完整归档（原始 `.tar.gz` 字节）复制/硬链到 `INFERBENCH_AGENT_PACKAGES_DIR`，并在 `control.env` 写入该目录。无需手工同目录铺垫或上传；验证两架构 `agent-packages --arch x86_64|aarch64` 均非空。
- `POST /v1/nodes/agent-packages/upload` 接收 raw body，上限 **512 MiB**，用于**替换/轮换**完整独立 `inferbench-agent-<arch>-<version>-<date>.tar.gz`（Manifest role=`agent`、完整 runtime/pydeps/toolchains/11 Skills/离线分析），落盘至第一个搜索目录。文件名必须显式区分 `x86_64`/`aarch64`；旧 `.run`、仅控制面包或 source-only 产物不属于 canonical 节点种子。
- 异构 Control→Agent 仍在 Control 与目标节点各执行一次安装/部署；Control 自动预置的另一架构包应能通过 `deploy-agent --arch <opposite-arch>` 自动选中，`package_name` 为 `inferbench-agent-<target_arch>-*`。`self` 与 `embedded` 两个包都是完整平台，不会装成最小 core 或错误角色。
- 目标架构缺包表示种子/安装异常，`deploy-agent` 错误列出已检测架构；先检查控制面安装日志、`agent-packages/SHA256SUMS`/manifest 与 `INFERBENCH_AGENT_PACKAGES_DIR`，并用匹配 Control 架构的 canonical installer 修复。严重缺失会 fail-closed。仅替换种子时上传同架构完整独立 Agent；显式 `package_path` 架构与目标节点不一致会被直接拒绝。

## 3. SSH 部署任务状态机

| 字段 | 取值 / 含义 |
|---|---|
| `status` | `running` / `pushed` / `installed` / `failed` |
| `phase` | 当前子阶段（如连接、推送、安装、注册探测） |
| `mode` | `push_and_install`（root 且自动安装）或 `push_only`（非 root 或 `--no-auto-install`） |
| `installed` | 远端安装脚本是否执行完成 |
| `agent_verified` | 控制面是否成功探测到 Agent 健康响应 |
| `manual_install_command` | `push_only` 模式下返回带 `sudo` 的手工安装命令 |

`deploy-agent` 的 `control_url` 优先取 `--target-control-url`，未传时回落到执行 CLI 的 `INFERBENCH_CONTROL_URL`。在控制面主机本地执行时该值通常是 `http://127.0.0.1:8800`，不能供远程节点使用；因此跨节点部署必须显式传入节点可达地址（如 `http://<CONTROL_REACHABLE_IP>:8800`）。canonical 路径从 Control 自动预置的完整独立 Agent 中按 `--arch` 选包并解出 `deploy/bootstrap-agent.sh`，再以 `--kit-tar <archive> --mode agent` 调用；校验 `package_name=inferbench-agent-<target_arch>-*` 与 `agent_verified=true`。只有本地兼容 `.run` 才固定追加 `--mode agent`，不得把统一 installer 当成节点种子。

## 4. 独占租约与看门狗

- 租约以 `node_id` 唯一：同一算力节点同时只允许一个实验阶段持有租约（冲突返回 HTTP `409 LeaseConflictError`）。
- 节点代理路由：`POST /v1/lease/{acquire|renew|release}`。
- 实验运行期间控制面按 `ttl_sec / 3` 周期续租；控制面失联或租约过期时，Agent `lease_watchdog` 自动终止孤儿压测进程组并释放锁。
- 租约未释放期间调用 `DELETE /v1/nodes/{node_id}` 会被 409 拒绝。
