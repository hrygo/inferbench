# InferBench Agent Skills 体系总览

InferBench 用 **1 个主控编排 Skill + 4 个职责正交的专业 Skill** 覆盖 **控制面 → 双模双轨发压 → 异步导出 → 离线分析 → 质量门禁与本地 K8s 仿真** 全链路。技能位于 `.agents/skills/`，可被任何支持 Agent Skills 的客户端加载。
当前代码面：24 个内置 profile（另加零压测 `env_probe`）、19 个原子实验、7 套场景配方、5 个 `init-spec` 预设；`tool_contract.json` 的 `tools` 为 18 个 `inferbench api` 工具，`node_deploy_tools` 为 6 个节点 SSH 部署 HTTP 工具。

## 1. 技能矩阵与职责边界

| Skill | 路径 | 核心职责 | 显式边界（不负责） |
| --- | --- | --- | --- |
| **`inferbench-operator`** | `.agents/skills/inferbench-operator/SKILL.md` | **主控编排**：两阶段“人工确认前规划 → 确认后无人值守执行”、作业等待与异步导出 | 节点扩容细则、代码回归门禁 |
| **`inferbench-fleet`** | `.agents/skills/inferbench-fleet/SKILL.md` | **节点舰队与租约治理**：节点注册、心跳、时钟漂移（`< 100 ms`）、`bootstrap-agent.sh`、Web UI SSH 一键部署（安装包上传 / ssh-test / deploy-agent / agent_verified / 节点删除）、协议版本与互斥租约 | 实验矩阵设计、离线判分 |
| **`inferbench-loadgen`** | `.agents/skills/inferbench-loadgen/SKILL.md` | **双模 × 四引擎路由**：`remote` / `local_agent` × `httpx` / `evalscope` / `sglang_bench` / `vllm_bench`、24 个 profile 选型（含 `conversation_replay`、`soak_endurance` 等）、`portable` 与 `native` 离线边界 | 节点部署、离线报告渲染 |
| **`inferbench-analysis`** | `.agents/skills/inferbench-analysis/SKILL.md` | **证据仓与离线分析**：隔离/净化、逐轮证据入库、S0 审计与硬件/运行时元数据抽取、5 维智力沙箱与真实 intel 套件判分、TP4 H1–H6 分诊、`warehouse inspect` / `backup`、`evidence verify` 与 `tuning-evidence-publication/v2` 发布 | 在线发起压测、节点管理、周报台账直写 |
| **`inferbench-qa`** | `.agents/skills/inferbench-qa/SKILL.md` | **构建、门禁与故障分诊**：`build-kit`、`ruff` + 回归单测、`ErrorEnvelope` 分层分诊、防黑洞等待（`<= 95s`）、本地 K8s 仿真 | 替代人工确认实验计划 |

## 2. 端到端协作流

```text
用户自然语言请求
  │
  ▼
inferbench-operator（主控编排）
  ├─ 0. 节点纳管（bootstrap 或 Web UI SSH 一键部署）──► inferbench-fleet
  ├─ 1. 节点体检 / 租约检查 ───────► inferbench-fleet（GET /v1/nodes、bootstrap-command）
  ├─ 2. 选型双模发压与离线输入 ───► inferbench-loadgen（toolchain status、plan_experiment）
  ├─ 3. [硬门禁] 展示阶段矩阵与 warnings，等待人工显式确认
  ├─ 4. 确认后无人值守执行 ───────► confirm_experiment + wait_job (<=95s) + abort_experiment
  ├─ 5. 按范围异步导出脱敏快照 ───► create_export (?async=true) + get_export
  ├─ 6. 证据入库 / 离线分析 / v2 发布 ─► inferbench-analysis
  └─ 7. 异常分诊 / 构建 / 回归 ───► inferbench-qa（ErrorEnvelope、build-kit、verify-k8s.sh）
```

## 3. 工具契约

`inferbench/interfaces/dsh_skills/tool_contract.json` 描述 18 个 REST 工具、鉴权头（`X-Cluster-Token`、`X-Protocol-Version`）、`X-Actor` 与确认门禁；与 `inferbench api <action>` 子命令一一映射：

| 工具名 | HTTP | `inferbench api` 子命令 | 归属 Skill |
| --- | --- | --- | --- |
| `health` | `GET /v1/health` | `inferbench api health` | `inferbench-fleet` / `inferbench-operator` |
| `list_nodes` | `GET /v1/nodes` | `inferbench api nodes` | `inferbench-fleet` / `inferbench-operator` |
| `probe_node_models` | `GET /v1/nodes/{node_id}/models` | `inferbench api models --node-id <id>` | `inferbench-fleet` / `inferbench-operator` |
| `collect_preflight` | `POST /v1/nodes/{node_id}/preflight` | `inferbench api preflight --node-id <id>` | `inferbench-fleet` / `inferbench-operator` |
| `get_bootstrap_command` | `POST /v1/nodes/bootstrap-command` | `inferbench api bootstrap` | `inferbench-fleet` |
| `list_atoms` | `GET /v1/catalog/atoms` | `inferbench api atoms` | `inferbench-loadgen` / `inferbench-operator` |
| `compose_experiment` | `POST /v1/experiments/compose` | `inferbench api compose ...` | `inferbench-loadgen` / `inferbench-operator` |
| `list_experiments` | `GET /v1/experiments` | `inferbench api experiments` | `inferbench-operator` |
| `plan_experiment` | `POST /v1/experiments/plan` | `inferbench api plan --spec-json <file>` | `inferbench-operator` / `inferbench-loadgen` |
| `get_experiment` | `GET /v1/experiments/{experiment_id}` | `inferbench api get-experiment --experiment-id <id>` | `inferbench-operator` |
| `confirm_experiment` | `POST /v1/experiments/{experiment_id}/confirm` | `inferbench api confirm --experiment-id <id> --expected-version <v> --idempotency-key <k> --wait` | `inferbench-operator` |
| `abort_experiment` | `POST /v1/experiments/{experiment_id}/abort` | `inferbench api abort --experiment-id <id>` | `inferbench-operator` / `inferbench-qa` |
| `get_run` | `GET /v1/runs/{run_id}` | `inferbench api run --run-id <id>` | `inferbench-operator` / `inferbench-analysis` |
| `get_job` | `GET /v1/jobs/{job_id}` | `inferbench api job --job-id <id>` | `inferbench-operator` / `inferbench-qa` |
| `wait_job` | `GET /v1/jobs/{job_id}/wait` | `inferbench api wait --job-id <id> --max-wait 90` | `inferbench-operator` / `inferbench-qa` |
| `create_export` | `POST /v1/exports` | `inferbench api export --experiment-id <id> --async` | `inferbench-operator` / `inferbench-analysis` |
| `get_export` | `GET /v1/exports/{export_id}` | `inferbench api get-export --export-id <id>` | `inferbench-operator` / `inferbench-analysis` |
| `download_export` | `GET /v1/exports/{export_id}/download` | `inferbench api download-export --export-id <id> --output var/handback/<file>.tar.gz` | `inferbench-operator` |

同一文件的 `node_deploy_tools` 列出 6 个只走 Control Plane HTTP / Web UI 的节点部署接口（**没有** `inferbench api` 子命令，口令不会回显或落库）：

| 工具名 | HTTP | 入口 | 归属 Skill |
| --- | --- | --- | --- |
| `list_agent_packages` | `GET /v1/nodes/agent-packages?arch=<arch>` | Web UI 节点部署面板 | `inferbench-fleet` |
| `upload_agent_package` | `POST /v1/nodes/agent-packages/upload?filename=<name>`（raw body，≤512 MiB） | Web UI | `inferbench-fleet` |
| `test_node_ssh` | `POST /v1/nodes/ssh-test` | Web UI | `inferbench-fleet` |
| `deploy_node_agent` | `POST /v1/nodes/deploy-agent` | Web UI | `inferbench-fleet` |
| `get_node_agent_deploy` | `GET /v1/nodes/deploy-agent/{deploy_id}` | Web UI | `inferbench-fleet` |
| `delete_node` | `DELETE /v1/nodes/{node_id}`（有活跃租约时 409） | HTTP / Web UI | `inferbench-fleet` |

> **开箱约定**：`OfflineKitBuilder` 把独立 `inferbench` 发行树（含仓库根 `pyproject.toml`）、控制面所需的 `inferbench-{operator,fleet,loadgen,qa}`、本总览文档与顶层 `QUICKSTART.md` 打入离线发行包（不打入离线分析用的 `inferbench-analysis`）。`deploy/install-inferbench.sh` 提供 `all` / `control` / `agent` 统一开箱安装，`deploy/install-control.sh` 与 `deploy/bootstrap-agent.sh` 校验 release 内独立包元数据并支持 systemd/纯进程自动托管，安装 `/opt/inferbench/bin/inferbench` 并软链到 `/usr/local/bin/inferbench`，生成 `chmod 600` 的 `control.env` / `agent.env` 与 `chmod 640` 的 `/etc/inferbench/dsh-client.env`（CLI 自动加载），内置 60s 健康检查、注册关联确认与失败自动回滚。Node Agent 启动时读取 `INFERBENCH_CONTROL_URL` 自动注册并周期上报心跳；控制面在心跳超时 `>90s` 时将其收敛为 `offline` 并在规划阶段拦截。`inferbench doctor --strict` 的六项检查为 `python_runtime` / `core_dependencies` / `client_env` / `skills_and_contract` / `external_toolchains` / `control_plane`；`external_toolchains` 走实时 `detect()`，`control_plane` 识别 `/v1/health` 的 `status: ok`（不带 `ok` 字段），任一 WARN 也会非零退出。常用入口：`inferbench doctor --strict`、`inferbench init-spec --preset <ab|s1_acceptance|intel|tp_quality_probe|long_context>`、`inferbench api run-e2e`。

## 4. 体系级共享红线

1. **先确认后执行**：任何实验在调用 `confirm_experiment` 前必须展示完整阶段矩阵、预估耗时与 `warnings` 并获人工确认。
2. **服务器无固定角色**：角色、模型与端口一律以实时探测或最新 S0 采集为准。
3. **防黑洞等待**：`wait_job` 单次硬上限 `95s`，单回合累计轮询不超过 `100s`。
4. **隐私与凭据脱敏**：严禁存储 / 回显 Token、口令或私钥；逐请求追踪严禁落盘 256K 原始 prompt 正文。
5. **写入主权单向流动**：Control Plane 是原始实验事实唯一 SSOT，离线分析只读取导出归档并写派生结果与契约。
