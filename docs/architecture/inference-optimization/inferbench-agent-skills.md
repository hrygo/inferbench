# InferBench Agent Skills 体系总览（1 + 10 Agent-First）

InferBench 采用 **1 个主控编排 Skill + 10 个职责正交的专业 Skill**（两架构 canonical installer、两个完整独立 Agent 包及纯文本 `inferbench-agent-skills-<version>.zip` 均携带全部 11 个；Apple Silicon macOS 分析包携带 `inferbench-analysis`、`inferbench-qa`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-topology` 5 个与 `.agents/AGENTS.md`；wheel/sdist 不携带 Skills 目录），与 8 视图 Web UI（含单一集中式 `#offline` 离线工作台）**100% 并行**。所有控制面与执行面操作均经由 Control Plane HTTP API 发起（已移除冗余 `inferbench api` CLI 包装层），支持完全脱离 UI 完成 Day-0 初始化、节点纳管、拓扑审计、发压规划、多臂 A/B/N 对照、确认执行、实时观测、脱敏导出、离线分析与质量门禁全链路。

> **HTTP-first 单真源与零 CLI 解耦**：Skills 以 Remote HTTP API 为唯一控制面契约（`tool_contract.json` + 纯文本 `inferbench-agent-skills-<version>.zip`，不含 `.whl` 或二进制）。任意具备 HTTP 能力的 Agent（Claude Code / Codex / Cursor / 云端 Agent / 脚本）只需 Control Plane 地址与**使用者自己的个人 Token**（`INFERBENCH_TOKEN`），无需安装 InferBench CLI 或 `dsh-client.env`。

当前代码面：**24 个内置 profile（另加零压测 `env_probe`，100% MECE 一一映射）、25 个原子实验（11 大类）、8 套场景配方、5 个 `init-spec` 预设**；`tool_contract.json` 覆盖 **111 个 Control Plane 工具**（`tools` 101 个 + `node_deploy_tools` 10 个），全部与 Control API 路由及归属 Skill 一一对齐。

## 1. 技能矩阵与职责边界

| Skill | 区域 | 入口路径 | 核心职责 | 显式边界（不负责） |
|---|---|---|---|---|
| **`inferbench-operator`** | 主控编排 | `.agents/skills/inferbench-operator/SKILL.md` | **主控编排**：Agent-First 统一入口、两阶段人工确认 → 无人值守闭环、任务续接、异步导出、导出快照事后诊断与跨技能路由 | 具体安装细则、SSH 扩容、底层代码门禁 |
| **`inferbench-init`** | Day-0 初始化 | `.agents/skills/inferbench-init/SKILL.md` | **全环境 canonical Day-0 初始化与交付**：双架构 `inferbench-installer-*.tar.gz`（内嵌另一架构完整 Agent）、两个完整独立 `inferbench-agent-*.tar.gz`、wheel/sdist、源码 loopback、非 root/容器/K8s、macOS 分析包初始化、`dsh-client.env` 配置、`inferbench-service`、自动预置两架构完整 Agent 种子、60s 回滚与 `doctor --strict` 6/6 门禁 | 批量 SSH 扩节点执行、实验矩阵规划 |
| **`inferbench-fleet`** | 舰队与租约 | `.agents/skills/inferbench-fleet/SKILL.md` | **节点舰队与租约治理**：节点列表/注册/删除、canonical 自动预置的双架构完整 `agent-packages`（仅替换种子才上传）、SSH 预检、一键部署（零明文密码）、自举命令、版本漂移扫描、免 SSH 原生批量 OTA（金丝雀/受控并发/失败熔断）、心跳/时钟漂移（`< 100 ms`）、S0 预检与独占租约 | 实时曲线分析、实验矩阵设计、离线判分 |
| **`inferbench-loadgen`** | 发压与配方 | `.agents/skills/inferbench-loadgen/SKILL.md` | **双模 × 四引擎路由**：`remote`/`local_agent` × `httpx`/`evalscope`/`sglang_bench`/`vllm_bench`、24 个内置 profile（+ `env_probe`）、25 原子 / 8 配方 / 5 预设与离线输入边界；**导出快照事后口径审计**：并发名实、intensity/warmup/goodput、cold/warm 与客户端/服务端归因边界（见 [`references/metric-audit.md`](../../../.agents/skills/inferbench-loadgen/references/metric-audit.md)） | 节点部署、离线报告渲染、证据入库/判分 |
| **`inferbench-study`** | 多臂 Study | `.agents/skills/inferbench-study/SKILL.md` | **多臂 A/B/N Study 交互式创建与编排**：支持实验想法（Idea-First）与完整实验方案 Markdown（Doc-First）双模式多轮追问、实时服务对齐、静态/OFAT/引擎规则预检、创建 `DRAFT` 及预检/门禁/记分卡/Finals/发布回滚 | 单实验规划（转 `inferbench-loadgen`）、节点纳管（转 `inferbench-fleet`） |
| **`inferbench-observability`** | 可观测性 | `.agents/skills/inferbench-observability/SKILL.md` | **全栈可观测性**：集群总览、单卡矩阵、历史降采样遥测（`raw`/`1m`/`15m`）、15s 滑动窗口进度、脱敏进程指纹、采样器远程启停与统一告警事件 | 拓扑拼接、离线归档入库 |
| **`inferbench-topology`** | 拓扑发现 | `.agents/skills/inferbench-topology/SKILL.md` | **自动推理拓扑图**：硬件互连/NUMA、K8s 与多端口 PID 聚合、SGLang/vLLM/MindIE 并行与 PD 角色解析、Union-Find 全局图与 revision 变更审计 | SSH 部署、实时遥测曲线 |
| **`inferbench-qa`** | 质量门禁 | `.agents/skills/inferbench-qa/SKILL.md` | **构建、门禁与故障分诊**：`ruff` + 回归单测、canonical 两阶段 `build-kit --artifact-profile agent` → `installer` 构建、默认 7 个发行资产（可选 macOS 启用后 8 个）逐包与内嵌 Agent 原始字节校验、双向 QEMU/Docker 异构交付、`ErrorEnvelope` 三层与外部引擎失败分诊、防黑洞等待（`<= 95s`）与本地 K8s 仿真 | 替代人工确认实验计划、性能/并发指标口径复核（转 `inferbench-loadgen`） |
| **`inferbench-analysis`** | 离线分析 | `.agents/skills/inferbench-analysis/SKILL.md` | **证据仓与离线分析**：`quarantine/` 与 `vault/` 物理分离、SQLite WAL 不可变修订、S0 审计、统一 500 题智能判分、TP4 H1–H6 分诊、`warehouse inspect`/`backup`、`evidence verify` 与 `tuning-evidence-publication/v2`（≤16 KiB） | 在线发起压测、节点管理、周报台账直写、导出快照的并发/吞吐口径与运行失败归因（分别转 loadgen/qa） |

每个 Skill 均采用渐进披露结构：`SKILL.md`（精简操作手册）+ `agents/openai.yaml`（界面元信息）+ `references/*.md`（深度参数、契约与排障速查）。

### 1.1 安装与初始化技能闭环

`inferbench-operator` 负责把任何用户场景路由到唯一主责 Skill；`inferbench-init` 是 Day-0 安装/初始化/升级/回滚的唯一入口，覆盖「环境 → 安装包 → 角色 → 托管方式」四问决策，并通过 [`.agents/skills/inferbench-init/references/installation-scenario-matrix.md`](../../../.agents/skills/inferbench-init/references/installation-scenario-matrix.md) 把全部官方发行物映射到初始化命令、验收门禁与回滚边界。

- **Linux 生产**：两架构 `inferbench-installer-<arch>-<version>-<date>.tar.gz` 统一安装包（`--mode all|control|agent`，每个内嵌另一架构完整 Agent）与两架构完整独立 `inferbench-agent-<arch>-<version>-<date>.tar.gz`（均可单独安装，同架构 Agent 字节与对应 installer 内嵌副本一致）；支持 systemd / process / none 托管、非 root 自定义目录、容器与 K8s。Release 不发布 legacy offline-kit、独立 control 归档或 `.run`。
- **异构节点纳管**：Control installer 安装后自动校验并预置 x86_64 + aarch64 两个完整 Agent 到 `agent-packages` 目录，每架构 Control→另一架构 Agent 可直接部署；`--mode all` 仍只启动控制面本机 Agent，每个远程算力节点由 `inferbench-fleet` 通过 `agent-packages` 列表 / `ssh-test` / `deploy-agent --arch <target> --target-control-url ...` / `bootstrap` 逐个纳管，普通路径无需上传；仅替换种子时上传完整独立 Agent。独立 Agent 安装也会生成 `dsh-client.env`（`0640`，支持 `--dsh-group`）。
- **Python 集成**：wheel/sdist 与 `[control]` / `[agent]` / `[analysis]` / `[dev]` extras 由 `inferbench-init` 路径 C 覆盖，但不承诺气隙全功能或 `doctor --strict` 6/6。
- **Apple Silicon macOS**：仅 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`（路径 E），做离线分析与 Docker Desktop 本机 K8s 仿真；不提供原生控制面、`.run` 或 launchd/systemd。
- **发行验证**：`inferbench-qa` 的 `release-assets-and-verification.md` 逐包列明默认 7 个 Release 资产（wheel、sdist、两架构 installer、两架构完整 Agent、`SHA256SUMS`）及 `BUILD_MACOS_RELEASE=true` 可选启用的 macOS 分析包的平台、用途与验收命令；GitHub CI 分两阶段构建原生架构 Agent/installer，验证内嵌另一架构完整 Agent 的原始字节，并以真实 Docker 执行 all-in-one、SSH 逐节点部署、独立 Agent 与双向 QEMU 异构 Control→Agent，直到所有节点 `online` 且两端 `doctor --strict` PASS。

## 2. 远程 Agent 接入与个人 Token

控制面直接分发 skills 与工具契约（全部受个人 Token 保护，无凭据泄漏）：

| 端点 | 说明 |
|---|---|
| `GET /v1/agent/manifest` | 服务版本、协议、认证方式、skills 索引、工具契约与 OpenAPI 地址 |
| `GET /v1/agent/agents-md` | 当前 Control Plane 分发的运行时 AGENTS.md 内容（源 `.agents/AGENTS.md`，根 `AGENTS.md` 的运行时子集；纯文本 JSON） |
| `GET /v1/agent/skills/{name}` | 单个 skill 的 `SKILL.md`、`agents/openai.yaml` 与 `references/` 内容 |
| `GET /v1/agent/tool-contract` | `tool_contract.json` 全量 112 工具契约 |
| `GET /v1/agent/bundle` | 运行时 `AGENTS.md` 与全部 11 个 skills 的 zip 包，可解压到任意 Agent 的 skills 目录 |

认证头支持 `X-Cluster-Token: <token>` 与 `Authorization: Bearer <token>`；`X-Actor` 仅表示 `human` / `dsh_agent` / `scheduler`。控制面按 Token 解析显示名并写入 `experiments.owner_name`、`plan_targets.owner_name`、`leases.owner_name` 与事件 `actor_name`。

- **个人 Token**：`INFERBENCH_TOKEN` 是使用者个人 Token 的首选环境变量；CLI 优先级为显式 `--token-file`（`--cluster-token` 仅兼容）→ `INFERBENCH_TOKEN`（环境变量 → env 文件）→ `INFERBENCH_CLUSTER_TOKEN`（仅进程环境变量）。共享 `dsh-client.env` 不再写入管理员 Token。
- **管理员/服务 Token**：`INFERBENCH_CLUSTER_TOKEN` 保留给管理员与 Control Plane → Node Agent 认证；普通使用者不要复用。节点注册/心跳、安装包上传、SSH 预检与部署、拓扑上报/刷新、遥测采样器启停、删除节点仅接受管理员 Token；确认与中止实验仅限实验创建人或管理员。显示名必须唯一且不能与管理员显示名相同。
- **SSE 认证**：浏览器 `EventSource` 不能自定义请求头，Web UI 先用认证头调用 `POST /v1/events/ticket` 换取 120s 短期票据，再连接 `GET /v1/events?ticket=<ticket>`；个人 Token 不进入 URL 或访问日志。
- **技能目录发现**：控制面依次查找 `--skills-dir`、`INFERBENCH_SKILLS_DIR`、安装根 `.agents/skills` 与 `inferbench/interfaces/dsh_skills/skills`；缺失时 `manifest.skills_available=false` 并在 skill 端点返回 404。

远程使用示例：

```bash
export INFERBENCH_CONTROL_URL="http://<control-host>:8800"
export INFERBENCH_TOKEN="<your-personal-token>"
curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/agent/manifest"
curl -sS -H "Authorization: Bearer $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/agent/skills/inferbench-operator"
```

### 2.1 多臂 Study 控制面工具

路线 `/v1/studies` 提供 21 个 HTTP 工具（`study-create` / `study-aggregate` / `studies` / `study` / `study-update` / `study-validate` / `study-preflight` / `study-confirm` / `study-resume` / `study-retry-arm` / `study-skip-arm` / `study-abort` / `study-waiver` / `study-waivers` / `study-scorecard` / `study-select-winner` / `study-finals` / `study-s4` / `study-promote` / `study-rollback` / `study-trace`）。全部支持 `If-Match` 乐观锁、`X-Actor` 审计归属；异步动作返回 `job_id`，静态校验、Preflight dry-run 与记分卡零副作用。`inferbench study ...` 保留为本地直接操作入口，远程统一走 `/v1/studies` HTTP API。

## 3. Web UI 8 视图 ↔ Agent-First 并行对照

| Web UI 视图（分组） | 主责 Skills | 代表性 HTTP API 工具 |
|---|---|---|
| `overview`（总览） | `inferbench-operator` / `inferbench-observability` / `inferbench-init` | `health`、`obs-overview`、`nodes`、`experiments`、`obs-events`、`upgrade-readiness`、`installer-packages`、`upload-installer-package`、`platform-upgrade`、`platform-upgrade-status` |
| `compose`（单次压测 · 实验评测） | `inferbench-loadgen` / `inferbench-operator` | `atoms`、`models`、`compose`、`plan` |
| `studies`（A/B/N 对照 · 实验评测） | `inferbench-study` / `inferbench-operator` | `study-create`、`studies`、`study`、`study-validate`、`study-preflight`、`study-confirm`、`study-resume`、`study-retry-arm`、`study-skip-arm`、`study-waiver`、`study-scorecard`、`study-select-winner`、`study-finals`、`study-s4`、`study-promote`、`study-rollback`、`study-abort` |
| `runs`（实验记录 · 实验评测） | `inferbench-operator` / `inferbench-observability` / `inferbench-qa` | `experiments`、`get-experiment`、`confirm`、`abort`、`run`、`run-telemetry`、`job`、`wait`、`run-e2e`、`export`、`get-export`、`download-export`、`import-snapshot` |
| `nodes`（算力节点 · 算力资源） | `inferbench-fleet` / `inferbench-observability` / `inferbench-init` | `nodes`、`register-node`、`models`、`preflight`、`bootstrap`、`agent-packages`、`upload-agent-package`、`ssh-test`、`deploy-agent`、`deploy-status`、`deploy-cancel`、`create-enrollment-code`、`enrollment-codes`、`revoke-enrollment-code`、`delete-node`、`upgrade-plan`、`upgrade-agents`、`list-upgrade-rollouts`、`get-upgrade-rollout`、`upgrade-rollout-action`、`node-obs`、`node-telemetry`、`node-processes`、`sampler-start`、`sampler-stop` |
| `services`（推理服务 · 算力资源） | `inferbench-topology` / `inferbench-operator` | `services`、`service`、`register-service`、`update-service`、`delete-service`、`sync-services` |
| `topology`（集群拓扑 · 算力资源） | `inferbench-topology` | `topology-global`、`topology-changes`、`topology-refresh-all`、`node-topology`、`node-topology-refresh` |
| `activity`（实时动态 · 观测审计） | `inferbench-observability` / `inferbench-topology` / `inferbench-qa` | `obs-events`、`topology-changes`、`job` |

## 4. 端到端协作流

```text
用户自然语言请求（完全脱离 Web UI）
  │
  ▼
inferbench-operator（Agent-First 主控编排）
  ├─ 0. Day-0 选包、初始化与体检 ──► inferbench-init（.run / offline kit / wheel / 源码 / macOS 分析包 → 按形态验收）
  ├─ 1. 节点入网与健康治理 ─────────► inferbench-fleet（agent-packages / ssh-test / deploy-agent / bootstrap）
  ├─ 2. 拓扑与变更审计 ─────────────► inferbench-topology（topology-refresh-all / topology-global / changes）
  ├─ 3. 双模四引擎选型与规划 ───────► inferbench-loadgen（atoms / compose --engine auto / plan）
  ├─ 4. [硬门禁] 展示阶段矩阵与 warnings，等待人工显式确认
  ├─ 5. 确认后无人值守执行 ─────────► confirm / run-e2e + wait (<=95s) + abort
  ├─ 6. 实时观测与压测护航 ─────────► inferbench-observability（obs-overview / run-telemetry / node-obs / events）
  ├─ 7. 按范围异步导出脱敏归档 ─────► export --async + get-export + download-export
  ├─ 8. 离线入库、分析与 v2 发布 ► inferbench-analysis（支持本机分析或导出副本独立分析）
  └─ 9. 异常分诊 / 构建 / 回归 ─────► inferbench-qa（ErrorEnvelope / build-kit / verify-k8s.sh）
```

## 5. 工具契约（111 个工具全量映射）

`inferbench/interfaces/dsh_skills/tool_contract.json` 定义 101 个 `tools` + 10 个 `node_deploy_tools`，全部带 `method`/`path`/`skill` 字段（无 `cli_subcommand` / `cli_wrapper`），由 `tests/inferbench/test_agent_skills_sync.py` 强制校验与 Control API 路由源码 100% 同步。

### 5.1 `tools`（101 个，含统一离线镜像导出、Upload-Once 暂存导入、隔离只读分析与分实例指标工具）

| 工具名 | HTTP | 逻辑操作名 | 归属 Skill |
|---|---|---|---|
| `health` | `GET /v1/health` | `health` | `inferbench-init` |
| `list_nodes` | `GET /v1/nodes` | `nodes` | `inferbench-fleet` |
| `register_node` | `POST /v1/nodes/register` | `register-node` | `inferbench-fleet` |
| `probe_node_models` | `GET /v1/nodes/{node_id}/models` | `models` | `inferbench-fleet` |
| `collect_preflight` | `POST /v1/nodes/{node_id}/preflight` | `preflight` | `inferbench-fleet` |
| `get_bootstrap_command` | `POST /v1/nodes/bootstrap-command` | `bootstrap` | `inferbench-fleet` |
| `list_atoms` | `GET /v1/catalog/atoms` | `atoms` | `inferbench-loadgen` |
| `compose_experiment` | `POST /v1/experiments/compose` | `compose`（支持 `intensity`/`concurrency_scale`/`sample_scale`/`overrides`/`execution_policy`/`strict_policy`） | `inferbench-loadgen` |
| `list_experiments` | `GET /v1/experiments` | `experiments` | `inferbench-operator` |
| `plan_experiment` | `POST /v1/experiments/plan` | `plan` | `inferbench-operator` |
| `get_experiment` | `GET /v1/experiments/{experiment_id}` | `get-experiment` | `inferbench-operator` |
| `confirm_experiment` | `POST /v1/experiments/{experiment_id}/confirm` | `confirm` | `inferbench-operator` |
| `abort_experiment` | `POST /v1/experiments/{experiment_id}/abort` | `abort` | `inferbench-operator` |
| `get_run` | `GET /v1/runs/{run_id}` | `run` | `inferbench-operator` |
| `get_run_telemetry` | `GET /v1/runs/{run_id}/telemetry` | `run-telemetry` | `inferbench-observability` |
| `get_run_environment` | `GET /v1/runs/{run_id}/environment` | `run-environment` | `inferbench-observability` |
| `get_observability_overview` | `GET /v1/observability/overview` | `obs-overview` | `inferbench-observability` |
| `get_node_observability` | `GET /v1/nodes/{node_id}/observability` | `node-obs` | `inferbench-observability` |
| `get_node_telemetry` | `GET /v1/nodes/{node_id}/telemetry` | `node-telemetry` | `inferbench-observability` |
| `probe_node_processes` | `GET /v1/nodes/{node_id}/processes` | `node-processes` | `inferbench-observability` |
| `list_observability_events` | `GET /v1/observability/events` | `obs-events` | `inferbench-observability` |
| `start_node_sampler` | `POST /v1/nodes/{node_id}/telemetry/sampler/start` | `sampler-start` | `inferbench-observability` |
| `stop_node_sampler` | `POST /v1/nodes/{node_id}/telemetry/sampler/stop` | `sampler-stop` | `inferbench-observability` |
| `get_node_topology` | `GET /v1/nodes/{node_id}/topology` | `node-topology` | `inferbench-topology` |
| `refresh_node_topology` | `POST /v1/nodes/{node_id}/topology/refresh` | `node-topology-refresh` | `inferbench-topology` |
| `get_global_topology` | `GET /v1/topology/global` | `topology-global` | `inferbench-topology` |
| `list_topology_changes` | `GET /v1/topology/changes` | `topology-changes` | `inferbench-topology` |
| `refresh_all_topologies` | `POST /v1/topology/refresh-all` | `topology-refresh-all` | `inferbench-topology` |
| `list_services` | `GET /v1/services` | `services` | `inferbench-topology` |
| `get_service` | `GET /v1/services/{service_id}` | `service` | `inferbench-topology` |
| `rediscover_service` | `POST /v1/services/{service_id}/rediscover` | `rediscover-service` | `inferbench-topology` |
| `create_service` | `POST /v1/services` | `register-service` | `inferbench-topology` |
| `update_service` | `PATCH /v1/services/{service_id}` | `update-service` | `inferbench-topology` |
| `delete_service` | `DELETE /v1/services/{service_id}` | `delete-service` | `inferbench-topology` |
| `sync_services` | `POST /v1/services/sync` | `sync-services` | `inferbench-topology` |
| `get_job` | `GET /v1/jobs/{job_id}` | `job` | `inferbench-operator` |
| `wait_job` | `GET /v1/jobs/{job_id}/wait` | `wait` | `inferbench-operator` |
| `plan_agent_upgrades` | `GET /v1/nodes/upgrade-plan` | `upgrade-plan` | `inferbench-fleet` |
| `create_upgrade_rollout` | `POST /v1/nodes/upgrade-rollouts` | `upgrade-agents` | `inferbench-fleet` |
| `list_upgrade_rollouts` | `GET /v1/nodes/upgrade-rollouts` | `list-upgrade-rollouts` | `inferbench-fleet` |
| `get_upgrade_rollout` | `GET /v1/nodes/upgrade-rollouts/{rollout_id}` | `get-upgrade-rollout` | `inferbench-fleet` |
| `upgrade_rollout_action` | `POST /v1/nodes/upgrade-rollouts/{rollout_id}/{action}` | `upgrade-rollout-action` | `inferbench-fleet` |
| `get_upgrade_readiness` | `GET /v1/system/upgrade-readiness` | `upgrade-readiness` | `inferbench-init` |
| `list_installer_packages` | `GET /v1/system/installer-packages` | `installer-packages` | `inferbench-init` |
| `upload_installer_package` | `POST /v1/system/installer-packages/upload` | `upload-installer-package` | `inferbench-init` |
| `start_platform_upgrade` | `POST /v1/system/platform-upgrade` | `platform-upgrade` | `inferbench-init` |
| `get_platform_upgrade_status` | `GET /v1/system/platform-upgrade/status` | `platform-upgrade-status` | `inferbench-init` |

| `create_export` | `POST /v1/mirrors/export` | 创建统一离线镜像导出/预览 | `inferbench-operator` |
| `get_export` | `GET /v1/mirrors/exports/{export_id}` | 查询导出任务 | `inferbench-operator` |
| `download_export` | `GET /v1/mirrors/exports/{export_id}/download` | 下载镜像归档 | `inferbench-operator` |
| `list_mirrors` | `GET /v1/mirrors` | 列出导出与导入批次 | `inferbench-operator` |
| `import_snapshot` | `POST /v1/mirrors/import/stage` | 单次上传并暂存校验 | `inferbench-operator` |
| `commit_mirror_import` | `POST /v1/mirrors/import/commit` | 提交暂存导入 | `inferbench-operator` |
| `delete_mirror_stage` | `DELETE /v1/mirrors/import/stage/{staged_token}` | 取消暂存 | `inferbench-operator` |
| `list_mirror_batches` | `GET /v1/mirrors/batches` | 批次列表 | `inferbench-operator` |
| `get_mirror_batch` | `GET /v1/mirrors/batches/{batch_id}` | 批次详情 | `inferbench-operator` |
| `activate_mirror_batch` | `POST /v1/mirrors/batches/{batch_id}/activate` | 切换活跃批次 | `inferbench-operator` |
| `delete_mirror_batch` | `DELETE /v1/mirrors/batches/{batch_id}` | 删除批次 | `inferbench-operator` |
| `compare_mirror_batches` | `GET /v1/mirrors/compare` | 双快照对比 | `inferbench-observability` |
| `get_mirror_overview` | `GET /v1/mirrors/batches/{batch_id}/overview` | 只读总览 | `inferbench-observability` |
| `list_mirror_nodes` | `GET /v1/mirrors/batches/{batch_id}/nodes` | 只读节点列表 | `inferbench-observability` |
| `get_mirror_node_observability` | `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/observability` | 节点观测详情 | `inferbench-observability` |
| `get_mirror_node_telemetry` | `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/telemetry` | 节点遥测 | `inferbench-observability` |
| `list_mirror_services` | `GET /v1/mirrors/batches/{batch_id}/services` | 服务列表 | `inferbench-observability` |
| `get_mirror_service` | `GET /v1/mirrors/batches/{batch_id}/services/{service_id}` | 服务详情 | `inferbench-observability` |
| `get_mirror_service_telemetry` | `GET /v1/mirrors/batches/{batch_id}/services/{service_id}/telemetry` | 服务遥测 | `inferbench-observability` |
| `get_mirror_global_topology` | `GET /v1/mirrors/batches/{batch_id}/topology/global` | 冻结全局拓扑 | `inferbench-topology` |
| `get_mirror_node_topology` | `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/topology` | 节点拓扑 | `inferbench-topology` |
| `list_mirror_topology_changes` | `GET /v1/mirrors/batches/{batch_id}/topology/changes` | 拓扑变更 | `inferbench-topology` |
| `list_mirror_events` | `GET /v1/mirrors/batches/{batch_id}/events` | 离线事件 | `inferbench-observability` |
| `list_mirror_linked_experiments` | `GET /v1/mirrors/batches/{batch_id}/linked-experiments` | 关联实验 | `inferbench-observability` |
| `query_mirror_instance_metrics` | `GET /v1/mirrors/batches/{batch_id}/metrics/instances` | 分实例指标摘要 | `inferbench-analysis` |
| `query_mirror_instance_series` | `GET /v1/mirrors/batches/{batch_id}/metrics/instances/{instance_id}/series` | 分实例时序 | `inferbench-analysis` |

### 5.2 `node_deploy_tools`（10 个，HTTP / Web UI 双轨可用）

| 工具名 | HTTP | 逻辑操作名 | 归属 Skill |
|---|---|---|---|
| `list_agent_packages` | `GET /v1/nodes/agent-packages` | `agent-packages` | `inferbench-fleet` |
| `upload_agent_package` | `POST /v1/nodes/agent-packages/upload` | `upload-agent-package` | `inferbench-fleet` |
| `test_node_ssh` | `POST /v1/nodes/ssh-test` | `ssh-test` | `inferbench-fleet` |
| `deploy_node_agent` | `POST /v1/nodes/deploy-agent` | `deploy-agent` | `inferbench-fleet` |
| `get_node_agent_deploy` | `GET /v1/nodes/deploy-agent/{deploy_id}` | `deploy-status` | `inferbench-fleet` |
| `cancel_node_agent_deploy` | `POST /v1/nodes/deploy-agent/{deploy_id}/cancel` | `deploy-cancel` | `inferbench-fleet` |
| `create_enrollment_code` | `POST /v1/nodes/enrollment-codes` | `create-enrollment-code` | `inferbench-fleet` |
| `list_enrollment_codes` | `GET /v1/nodes/enrollment-codes` | `enrollment-codes` | `inferbench-fleet` |
| `revoke_enrollment_code` | `DELETE /v1/nodes/enrollment-codes/{code_id}` | `revoke-enrollment-code` | `inferbench-fleet` |
| `delete_node` | `DELETE /v1/nodes/{node_id}` | `delete-node` | `inferbench-fleet` |

> **SSH 凭据安全约定**：CLI 不提供明文 `--ssh-password` 参数；仅从 `INFERBENCH_SSH_PASSWORD`、`--ssh-password-file` 或 `--ssh-password-stdin` 读取。密码可省略：留空时 Control Plane 以控制机默认 SSH 密钥/agent 登录（`BatchMode=yes`），提供密码时通过临时 `SSH_ASKPASS` 使用，且优先尝试密钥认证。密码不进入 argv、SQLite、SSE 或 HTTP 响应。

> **开箱与统一打包约定**：`OfflineKitBuilder` 将全部 11 个技能（含 `inferbench-study`、`inferbench-analysis`、`inferbench-admin`、`inferbench-onboarding`）、完整离线分析与证据仓模块、本总览、`tool_contract.json`、运行时指南 `.agents/AGENTS.md` 与 `QUICKSTART.md` 一并打入 canonical 统一 installer 和两个完整独立 Agent，同时支持导出统一脱敏离线镜像（`inferbench.mirror.v2`）供独立分析或共享。两阶段 `--artifact-profile agent` → `--artifact-profile installer --embedded-agent-archive <opposite>=<path>` 将另一架构完整 Agent 原始字节嵌入 installer 并写 `agent-packages/SHA256SUMS`；Control 安装自动预置两架构完整 Agent，支持双向异构交付。`--emit-role-archives` / `--emit-run` 及默认 legacy offline-kit 仅保留本地开发兼容，Release 不调用也不发布。`inferbench-service <control|agent> start|stop|restart|status|logs` 统一管理 systemd 与纯进程模式；`inferbench doctor --strict` 校验全部 6 项就绪指标（`python_runtime` / `core_dependencies` / `client_env` / `skills_and_contract` / `external_toolchains` / `control_plane`）。面向 Apple Silicon 的 `build-analysis-bundle` 另行产出 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`：内嵌 macOS ARM64 Python 运行时、`pydantic`/`jinja2`、`bin/inferbench`、`.agents/AGENTS.md`、`inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology` 5 个技能与 `deploy/k8s/`，仅用于离线分析和本机 K8s 仿真宿主（Control Plane / Agent 仍为 Linux arm64 容器），不提供原生 macOS 控制面、launchd/systemd 或 `.run`。

## 6. 体系级共享红线

1. **先确认后执行**：任何实验调用 `confirm` / `run-e2e` 前必须展示完整阶段矩阵、预估耗时与 `warnings` 并获人工确认。
2. **服务器无固定角色**：角色、模型与端口一律以实时 `nodes` / `models` / `topology-global` 或最新 S0 采集为准。
3. **防黑洞等待**：`wait_job` 与 `deploy-agent --wait` 单次硬上限 `95s`，单回合累计轮询 `<= 100s`。
4. **隐私与凭据脱敏**：严禁存储/回显 Token、SSH 口令或私钥；逐请求追踪严禁落盘 256K 原始 prompt 正文。
5. **写入主权单向流动**：Control Plane 是原始实验事实唯一 SSOT，离线分析与证据仓仅只读导出归档并写派生结果与 `tuning-evidence-publication/v2`。
