# AGENTS.md — InferBench

本文件面向在 InferBench 仓库及内网离线控制面环境工作的 AI Agent，记录仓库研发约定。面向 `inferbench-agent-skills.zip` 消费方的单一职责运行时子集维护在 [`.agents/AGENTS.md`](.agents/AGENTS.md)，其路由与运行时红线须与本文件同步；发布包、安装器与 Control API 分发运行时 `AGENTS.md` 时只读取该子集。

> **工作目录放置建议**：若您通过管理员分发的 `inferbench-agent-skills.zip` 接入 InferBench，建议将本 `AGENTS.md` 放到项目**工作目录根目录**（`./AGENTS.md`），并将其余技能目录解压至 `.agents/skills/`，以便本地 AI Agent 自动发现规则与全部技能。

## 1. 仓库定位与架构边界

- **单一发行包**：根 `pyproject.toml`（动态版本来自 `inferbench.__version__`，当前 `1.4.1`；Python `>=3.12`，不强制依赖第三方库），提供 4 个 optional extra：`control`、`agent`、`analysis`、`dev`。
- **Clean Architecture 四层**（依赖严格单向向内，由 `tests/inferbench/test_clean_architecture_boundaries.py` 静态守护）：
  - `inferbench/domain/` — 纯领域模型、状态机、策略阈值、拓扑与计算器（零框架、零 I/O）
  - `inferbench/ports/` — 结构性 `Protocol` 接口
  - `inferbench/application/` — 用例编排（舰队、规划、原子目录、拓扑服务、可观测服务、离线分析）
  - `inferbench/adapters/` — SQLite WAL、Hygon/Ascend 采集器、四引擎发压、导出、Vault/证据仓、分析、打包、v2 发布桥
  - `inferbench/interfaces/` — `inferbench` CLI、Control API（HTTP/SSE）、Node Agent API、8 视图 Web UI、`tool_contract.json`
- **统一全功能发行与离线导出副本**：
  - **不区分部署区域且全平台 Agent capable**：canonical Release 只发布两架构 `inferbench-installer-<arch>-*.tar.gz`（各内嵌另一架构完整独立 Agent）与两架构 `inferbench-agent-<arch>-*.tar.gz`；这 4 个 Linux 包都完整携带控制面、节点代理、拓扑/可观测、完整离线分析、Evidence Vault、SQLite WAL Warehouse、`publication_bridge.py`、`cmd_evidence.py`、全部 11 个 Skills（含 `inferbench-study`、`inferbench-analysis`、`inferbench-admin`、`inferbench-onboarding`）、研发总说明 `AGENTS.md` 及运行时子集 `.agents/AGENTS.md`。Control 安装即自动预置 x86_64 + aarch64 两个完整 Agent，异构节点直接 `deploy-agent`；本地 legacy `offline-kit`/control 归档与 `.run` 不是发布资产。
  - **脱敏待分析包副本导出**：支持导出脱敏分析包（`handback_v2`，`inferbench api export` / `download-export`），既可在本机分析，也可拷贝给他人或独立工作站复核入仓。

| 目录 | 职责 |
|---|---|
| `inferbench/` | 核心 Python 发行包（四层架构） |
| `inferbench/interfaces/web_ui/` | 8 视图静态 Web UI（`overview` 总览 / `compose` 单次压测 / `studies` A/B/N 对照 / `runs` 实验记录 / `nodes` 算力节点 / `services` 推理服务 / `topology` 集群拓扑 / `activity` 实时动态） |
| `inferbench/interfaces/dsh_skills/` | `tool_contract.json`（78 个工具：`tools` 72 + `node_deploy_tools` 6） |
| `.agents/AGENTS.md` | 运行时 Agent 指南（技能路由与运行时红线，根 `AGENTS.md` 的子集；打包/分发为 `AGENTS.md`） |
| `.agents/skills/` | 11 个 Agent Skills（`SKILL.md` + `agents/openai.yaml` + `references/`） |
| `deploy/` | 统一安装器、systemd 模板、`inferbench-service.sh` 与 `deploy/k8s/` 本地仿真脚本 |
| `tests/inferbench/` | 43 组离线单测与架构/契约同步门禁 |
| `docs/` | 架构、部署、Agent Skills 总览与 `docs/assets/*.svg` |

## 2. 技能路由（Agent-First 并行约定）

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

## 3. 强制红线（DO NOT VIOLATE）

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
6. **代码与文本规范**：受控模块（`cmd_api.py`、`main.py`、`atom_catalog.py`、`app*.js` 等）不得超过 `800` LOC；全部文本文件保持纯 UTF-8 LF（无 BOM、无 CRLF），防止 `OfflineKitBuilder` 校验失败。
7. **Git 与协作卫生**：保留工作区无关未提交改动；禁止使用破坏性 git 命令（如未获授权的 `reset --hard`、`clean -fd`、强制覆盖他人分支）。
8. **PR 合并清理**：PR 合并后必须删除对应远端分支（若平台未自动删除），并同步清理对应本地 worktree 和本地分支：先确认 PR 已合并、目标分支已同步且工作树无未提交或未合入改动，再用 `wt remove --foreground <分支>`；无法确认或清理失败时保留现场并报告原因，不得用 `-f`/`-D` 丢弃改动。

## 4. 变更同步矩阵

| 变更内容 | 必同步文件 | 必跑回归 |
|---|---|---|
| Control API 路由 / 参数 | `control_client.py`、`cmd_api.py`、`tool_contract.json`、对应 `.agents/skills/`、`inferbench-agent-skills.md` | `test_agent_skills_sync.py`、`test_cli_and_skills.py` |
| Profile / 原子实验 / 场景配方 | `profiles.py` / `atom_catalog.py`、`tool_contract.json`、`inferbench-loadgen`、`README.md`、`inferbench-agent-skills.md` | `test_agent_skills_sync.py` |
| `OFFLINE_KIT_ALLOWLIST` / 打包与 profile 逻辑 | `offline_kit_builder.py`、`artifact_profiles.py`、`payload_policy.py`、`inferbench-qa`、`inferbench/EGM.md` | `test_dsh_closed_loop.py`、`test_clean_architecture_boundaries.py`、`test_artifact_profiles.py`、`test_artifact_payload_policy.py`、`test_full_platform_agent_bank.py`（确认含完整分析、全部 11 技能与 `AGENTS.md`、`.agents/AGENTS.md`） |
| 安装器 / `deploy/*.sh` | `deploy/EGM.md`、`docs/deployment.md`、`inferbench-init` | `bash -n` 与安装器相关单测 |
| 跨层依赖或新模块 | `inferbench/EGM.md`、`docs/architecture.md` | `test_clean_architecture_boundaries.py` |

## 5. 标准验收命令

```bash
# 全量静态检查与单测
.venv/bin/ruff check .
.venv/bin/pytest -q

# 定向契约与架构门禁（快速校验）
.venv/bin/pytest -q \
  tests/inferbench/test_agent_skills_sync.py \
  tests/inferbench/test_cli_and_skills.py \
  tests/inferbench/test_dsh_closed_loop.py \
  tests/inferbench/test_clean_architecture_boundaries.py

# Shell 与 Web UI 语法校验
bash -n deploy/install-inferbench.sh deploy/install-control.sh deploy/bootstrap-agent.sh \
  deploy/inferbench-service.sh deploy/k8s/verify-k8s.sh \
  deploy/k8s/verify-installer-k8s.sh deploy/k8s/run-1221-ab-k8s.sh
for f in inferbench/interfaces/web_ui/app*.js; do node --check "$f"; done
```

> 本地 K8s 脚本（`deploy/k8s/verify-*.sh`、`run-1221-ab-k8s.sh`）会操作当前 `kubectl` context，仅在确认目标集群归属后执行。

## 6. 权威文档

[README.md](README.md) · [docs/architecture.md](docs/architecture.md) · [docs/deployment.md](docs/deployment.md) · [inferbench-agent-skills.md](docs/architecture/inference-optimization/inferbench-agent-skills.md) · [inferbench/EGM.md](inferbench/EGM.md) · [deploy/EGM.md](deploy/EGM.md)
