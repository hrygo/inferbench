# SSH 部署状态机、安装包规范与租约机制

## 1. 鉴权与协议头

- Control Plane 用户鉴权：`X-Cluster-Token: ${INFERBENCH_TOKEN}` 或 `Authorization: Bearer ${INFERBENCH_TOKEN}`（每位使用者配置自己的个人 Token，控制面按 Token 解析显示名并恒定时间比对）。
- 管理员与 Control Plane → Node Agent 服务鉴权：`X-Cluster-Token: ${INFERBENCH_CLUSTER_TOKEN}`（不下发到普通用户）。
- Node Agent 额外要求：`X-Protocol-Version: 1.0`；不暴露通用 Shell 执行端点，仅白名单路由。
- 操作来源标识：`X-Actor: dsh_agent | human | scheduler`。

## 2. 安装包发现与上传规则

- 控制面按顺序扫描：`INFERBENCH_AGENT_PACKAGES_DIR`（支持 `:` 分隔多个目录；控制面安装器默认写入 `<install-root>/kits`）→ `<state_dir>/kits` → `/opt/inferbench/kits` → `dist/kits`；重复目录自动去重。
- **安装自动预置**：任一架构 canonical Control installer（`--mode all/control`）验证 `agent-packages/SHA256SUMS` 后，把内嵌另一架构完整 Agent（`embedded`，原始 `.tar.gz` 字节）复制/硬链到 `INFERBENCH_AGENT_PACKAGES_DIR`，并由 release 完整 payload 现场导出本机架构完整 Agent 归档（`kit=inferbench-agent`、`role=agent`，文件名版本号/日期与内嵌包一致）写入同一目录，同时持久化到 `control.env`；按目标版本校验两架构覆盖，缺任一方均 fail-closed。无需手工同目录铺垫或上传；验证两架构 `agent-packages --arch x86_64|aarch64` 均非空。
- `POST /v1/nodes/agent-packages/upload` 接收 raw body，上限 **512 MiB**，用于**替换/轮换**完整独立 `inferbench-agent-<arch>-<version>-<date>.tar.gz`（Manifest role=`agent`、完整 runtime/pydeps/toolchains/11 Skills/离线分析），落盘至第一个搜索目录。文件名必须显式区分 `x86_64`/`aarch64`；旧 `.run`、仅控制面包或 source-only 产物不属于 canonical 节点种子。
- 异构 Control→Agent 仍在 Control 与目标节点各执行一次安装/部署；Control 自动预置的另一架构包（内嵌原始字节）与本机架构包（现场导出，版本号/日期一致）应能通过 `POST /v1/nodes/deploy-agent`（payload `"arch": "<target-arch>"`）自动选中，`package_name` 为 `inferbench-agent-<target_arch>-*`。两架构包都是完整平台，不会装成最小 core 或错误角色。
- 目标架构缺包表示种子/安装异常，`deploy-agent` 错误列出已检测架构；先检查控制面安装日志、`agent-packages/SHA256SUMS`/manifest 与 `INFERBENCH_AGENT_PACKAGES_DIR`，并用匹配 Control 架构的 canonical installer 修复。严重缺失会 fail-closed。仅替换种子时上传同架构完整独立 Agent；显式 `package_path` 架构与目标节点不一致会被直接拒绝。

## 3. SSH 部署任务状态机

| 字段 | 取值 / 含义 |
|---|---|
| `status` | `running` / `pushed` / `installed` / `failed` |
| `phase` | 当前子阶段（如连接、推送、安装、注册探测） |
| `mode` | `push_and_install`（root 且自动安装）或 `push_only`（非 root 或 `auto_install: false`） |
| `installed` | 远端安装脚本是否执行完成 |
| `agent_verified` | 控制面是否成功探测到 Agent 健康响应 |
| `manual_install_command` | `push_only` 模式下返回带 `sudo` 的手工安装命令 |

`deploy-agent` 的 `control_url` 字段在控制面本地执行时不可误填 `http://127.0.0.1:8800`，否则远端节点无法回连控制面；跨节点部署必须显式传入节点可达地址（如 `http://<CONTROL_REACHABLE_IP>:8800`）。canonical 路径从 Control 自动预置的完整独立 Agent 中按 `arch` 选包并解出 `deploy/bootstrap-agent.sh`，再以 `--kit-tar <archive> --mode agent` 调用；校验 `package_name=inferbench-agent-<target_arch>-*` 与 `agent_verified=true`。只有本地兼容 `.run` 才固定追加 `--mode agent`，不得把统一 installer 当成节点种子。

## 4. 独占租约与看门狗

- 租约以 `node_id` 唯一：同一算力节点同时只允许一个实验阶段持有租约（冲突返回 HTTP `409 LeaseConflictError`）。
- 节点代理路由：`POST /v1/lease/{acquire|renew|release}`。
- 实验运行期间控制面按 `ttl_sec / 3` 周期续租；控制面失联或租约过期时，Agent `lease_watchdog` 自动终止孤儿压测进程组并释放锁。
- 租约未释放期间调用 `DELETE /v1/nodes/{node_id}` 会被 409 拒绝。

## 5. 批量 OTA 状态机与边界细节

- **节点分类**：`eligible`（在线、非同宿、版本落后且目标架构有匹配 canonical 包）、`up_to_date` / `ahead`（`ahead` 仅 `allow_downgrade=true` 可选）、`co_located`（随控制面原子升级，直接调 `/v1/self-upgrade` 返回 `409 CO_LOCATED_CONTROL_HOST`）、`offline`（待上线后重试或走单机 `deploy-agent` / `bootstrap`）、`blocked`（缺失对应版本完整包）。
- **租约与排空**：`skip`（默认）跳过持有活跃租约或运行中压测的节点；`drain_wait` 通过 CAS 排空锁拒绝新实验规划（`409 NodeDrainingError`），等待活跃租约自然释放，超时转 `skipped`（不计入失败熔断）。禁止强抢租约中断在途压测。
- **滚动与熔断**：`canary_first` 首台 `succeeded` 后才放开并发（`max_concurrency` 1..8）；金丝雀 `skipped` 自动顺延下一台；金丝雀 `failed`/`rolled_back` 无论 `failure_threshold` 为何立即 `paused`（`canary_failed`）。`failure_threshold` 仅统计 `failed`+`rolled_back` 且只对 `running` 生效；`cancel` 进入 `cancelling`，在途收敛后转 `cancelled`；`retry-failed` 轮换新 `upgrade_id` 并递增 `attempt_count`。
- **幂等与验收**：`POST /v1/nodes/upgrade-rollouts` 必须携带 `X-Actor` 与 `Idempotency-Key`（同键异载荷返回 `409 IDEMPOTENCY_CONFLICT`）。以 `GET /v1/nodes` 的 `status=online` 与 `agent_version==target_version` 为准；`GET /v1/self-upgrade/status` 返回 Agent 侧 `state.json`（含脱敏 `output_tail` ≤ 4096B）。控制面/Agent 在途重启均会收敛为显式成功或失败状态。
