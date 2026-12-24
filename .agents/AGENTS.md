# AGENTS.md — InferBench Agent Skills 运行时指南

本文件是仓库根 `AGENTS.md` 的运行时子集，仅面向通过 `inferbench-agent-skills.zip`、`/v1/agent/*` 或已安装运行时使用 InferBench 的 AI Agent，记录工作目录放置、技能路由与运行时红线；仓库研发约定以根 `AGENTS.md` 为准。

> **工作目录放置建议**：若您通过管理员分发的 `inferbench-agent-skills.zip` 接入 InferBench，建议将本 `AGENTS.md` 放到项目**工作目录根目录**（`./AGENTS.md`），并将其余技能目录解压至 `.agents/skills/`，以便本地 AI Agent 自动发现规则与全部技能。

## 技能路由（Agent-First 并行约定）

所有控制面与执行面动作均可脱离 UI，通过 `inferbench api <action>` 与 `tool_contract.json` 100% 完成。按任务意图加载对应技能：

| 意图 | 技能 | 职责域 |
|---|---|---|
| 主控编排、两阶段人工确认、`run-e2e` 闭环、异步导出与跨技能路由 | `inferbench-operator` | 主控编排 |
| Day-0 初始化、`.tar.gz`/源码安装、`dsh-client.env`、`inferbench-service`、`doctor --strict` | `inferbench-init` | Day-0 初始化 |
| 节点注册/删除、包上传、SSH 预检与一键部署、自举命令、心跳/时钟漂移、S0 预检与租约 | `inferbench-fleet` | 舰队与租约 |
| `remote`/`local_agent` × 四引擎选型、24 Profile（+ `env_probe`）/19 原子/7 配方/5 预设与离线边界 | `inferbench-loadgen` | 发压与配方 |
| 已有实验导出快照的事后并发、吞吐/延迟口径复核与运行失败归因 | `inferbench-loadgen`（指标口径）+ `inferbench-qa`（ErrorEnvelope/失败分诊）；需入库/判分时叠加 `inferbench-analysis` | 实验事后诊断 |
| 多臂 A/B/N 对照实验（Study）交互式追问与创建（实验想法或完整 Markdown 方案）、静态校验、切臂门禁、记分卡、Finals 与两阶段采纳/回滚 | `inferbench-study` | 多臂 Study |
| 集群总览、单卡矩阵、降采样遥测、15s 滑动窗口、脱敏进程指纹、采样器启停与告警事件 | `inferbench-observability` | 可观测性 |
| 硬件互连/NUMA、K8s 与多端口 PID 聚合、SGLang/vLLM/MindIE 并行与 PD 角色、Union-Find 全局图 | `inferbench-topology` | 拓扑发现 |
| 回归门禁、`build-kit --artifact-profile agent` 与 `installer` 两阶段 canonical 构建、内嵌 Agent 字节一致与双方向异构交付验收、`ErrorEnvelope` 分诊与本地 K8s 仿真 | `inferbench-qa` | 质量门禁 |
| 用户与个人 Token 生命周期管理（创建、轮换、禁用/启用、删除、防误删护栏） | `inferbench-admin` | 管理员 |
| 新用户首次接入、`inferbench setup`、`~/.config/inferbench/client.env`（`0600`）与 Skills 下载 | `inferbench-onboarding` | 接入引导 |
| `handback_v2` 解包、`quarantine/`/`vault/`、不可变修订、S0/5D/TP4 分析与 `≤ 16 KiB` v2 摘要发布 | `inferbench-analysis` | 离线分析 |

各技能的详细操作、参数与排障边界以对应 `.agents/skills/<name>/SKILL.md` 及其 `references/` 为准。

## 运行时强制红线（DO NOT VIOLATE）

1. **两阶段人工确认**：`plan` 与 `compose` 绝不发起压测；调用 `confirm` 或 `run-e2e` 前必须展示阶段矩阵、预估耗时与 `warnings` 并获人工确认，请求必须携带 `If-Match`、`Idempotency-Key` 与 `X-Actor`。
2. **服务器无固定角色**：严禁凭节点名、注释或旧文档推断模型、端口或 PD/TP 角色；一律以实时 `inferbench api nodes`、`models`、`topology-global` 为准。
3. **凭据与隐私零泄漏（禁止敏感信息提交）**：
   - 严禁向代码、测试夹具、文档、commit message、PR 描述、GitHub Issue 及评论中提交任何真实敏感信息，包括但不限于：真实内网/公网 IP、主机名/节点名、内网 URL/域名、真实服务 ID/集群标识、账号、密码、Token、私钥、证书或客户业务数据。
   - 示例、文档、Issue/PR 与测试夹具仅允许使用 RFC 5737 保留地址（`203.0.113.0/24`、`198.51.100.0/24`）、`example.invalid`、`127.0.0.1` 或通用脱敏占位符（如 `<node-ip>`、`<pod-ip>`、`<service-id>`）。
   - 提交代码、更新 Issue 或发起 PR 前必须执行敏感信息自检；若不慎写入，必须立即脱敏替换后再提交。
   - `ssh-test` / `deploy-agent` 禁止明文 `--ssh-password` 参数；密码仅经 `INFERBENCH_SSH_PASSWORD`、`--ssh-password-file` 或 `--ssh-password-stdin` 读取。
   - 逐请求明细严禁落盘原始 prompt/response 正文（`FORBIDDEN_TRACE_BODY_KEYS`）。
4. **防黑洞与租约互斥**：`wait_job` 与 `deploy-agent --wait` 单次硬上限 `95s`，单回合累计轮询 `<= 100s`；遇 `409 LeaseConflictError` 严禁绕过租约强抢。
5. **运行态写入主权**：控制面运行期间禁止直接打开 `inferbench.db` 或 `telemetry.db` 写入；所有操作必须经 `inferbench api` 或 `inferbench-service`。
