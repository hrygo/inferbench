# InferBench Agent Skills 体系总览（1 + 10 Agent-First）

InferBench 采用 **1 个主控编排 Skill + 10 个职责正交的专业 Skill**（两架构 canonical installer、两个完整独立 Agent 包及纯文本 `inferbench-agent-skills-<version>.zip` 均携带全部 11 个；Apple Silicon macOS 分析包携带 `inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology` 5 个与 `.agents/AGENTS.md`；wheel/sdist 不携带 Skills 目录），与 Web UI 生产视图及单一集中式 `#offline` 离线工作台 **100% 并行**。所有控制面与执行面操作均经由 Control Plane HTTP API 发起，支持完全脱离 UI 完成 Day-0 初始化、节点纳管、拓扑审计、发压规划、多臂 A/B/N 对照、确认执行、实时观测、统一离线镜像导出/导入/对比、离线分析与质量门禁全链路。

> **HTTP-first 单真源与零 CLI 解耦**：Skills 以 Remote HTTP API 为唯一控制面契约（`tool_contract.json` + 纯文本 `inferbench-agent-skills-<version>.zip`，不含 `.whl` 或二进制）。任意具备 HTTP 能力的 Agent（Claude Code / Codex / Cursor / 云端 Agent / 脚本）只需 Control Plane 地址与**使用者自己的个人 Token**（`INFERBENCH_TOKEN`），无需安装 InferBench CLI 或 `dsh-client.env`。

当前代码面：**25 个内置 profile（另加零压测 `env_probe` 与 `cache_cleanup`，100% MECE 一一映射）、27 个原子实验（11 大类）、9 套场景配方、5 个 `init-spec` 预设**；`tool_contract.json` 覆盖 **119 个 Control Plane 工具**（`tools` 109 个 + `node_deploy_tools` 10 个），全部与 Control API 路由、鉴权等级及归属 Skill 一一对齐。

## 1. 技能矩阵与职责边界（11 Skills）

| Skill | 区域 | 入口路径 | 核心职责 | 显式边界（不负责） |
|---|---|---|---|---|
| **`inferbench-operator`** | 主控编排 | `.agents/skills/inferbench-operator/SKILL.md` | **主控编排**：Agent-First 统一入口、两阶段人工确认 → 无人值守闭环、任务续接、异步镜像导出、导出快照事后诊断与跨技能路由 | 具体安装细则、SSH 扩容、底层代码门禁 |
| **`inferbench-onboarding`** | 新用户接入 | `.agents/skills/inferbench-onboarding/SKILL.md` | **零 CLI 首次接入**：纯文本 Skills 包解压、`client.env`（`0600`）配置、`GET /v1/me` 身份与角色识别、按需 CLI 引导 | 服务端部署、节点扩容、用户管理 |
| **`inferbench-admin`** | 用户与权限 | `.agents/skills/inferbench-admin/SKILL.md` | **用户与 Token 生命周期**：创建、列出、轮换 Token、禁用/启用、删除用户与接入三件套交付（仅管理员） | 节点部署、实验规划、离线分析 |
| **`inferbench-init`** | Day-0 初始化 | `.agents/skills/inferbench-init/SKILL.md` | **全环境 canonical Day-0 初始化与升级交付**：双架构 `inferbench-installer-*.tar.gz`（内嵌另一架构完整 Agent）、两个完整独立 `inferbench-agent-*.tar.gz`、控制面原地升级与 60s 回滚、wheel/sdist、源码 loopback、非 root/容器/K8s、macOS 分析包、`dsh-client.env` 与 `inferbench doctor --strict` 6/6 门禁 | 批量 SSH 扩节点执行、实验矩阵规划 |
| **`inferbench-fleet`** | 舰队与租约 | `.agents/skills/inferbench-fleet/SKILL.md` | **节点舰队与租约治理**：节点列表/注册/删除、双架构完整 `agent-packages` 种子库、SSH 预检、一键部署（零明文密码）、自举命令、注册码、版本漂移扫描、免 SSH 批量 OTA（金丝雀/受控并发/失败熔断）、心跳/时钟漂移（`< 100 ms`）、S0 预检与独占租约 | 实时曲线分析、实验矩阵设计、离线判分 |
| **`inferbench-loadgen`** | 发压与配方 | `.agents/skills/inferbench-loadgen/SKILL.md` | **双模 × 四引擎路由**：`remote`/`local_agent` × `httpx`/`evalscope`/`sglang_bench`/`vllm_bench`、25 个内置 profile（+ `env_probe`/`cache_cleanup`）、27 原子 / 9 配方 / 5 预设、解耦 ISL/OSL 方差采样（`input_range_ratio`/`output_range_ratio`）、零依赖 `POST /tokenize` 自动校准（`prompt_length_calibration="auto"`）、真雪球多轮会话与信号量解耦因果调度（`context_growth_mode="snowball"`）、单调开环防协调遗漏与双口径 TTFT、`steady_state_window_mode` 稳态窗与通用 `duration_sec`、SLO 拐点分辨率与 Wilson CI、单路性能模式（`intensity="single_stream"` / `concurrency_steps`）、多阶段自定义列表（`overrides.<atom_id>.stages`，1–32 阶段）与离线输入边界；**导出快照口径审计**（见 [`references/metric-audit.md`](../../../.agents/skills/inferbench-loadgen/references/metric-audit.md)） | 节点部署、离线报告渲染、证据入库/判分 |
| **`inferbench-study`** | 多臂 Study | `.agents/skills/inferbench-study/SKILL.md` | **多臂 A/B/N Study 交互式创建与编排**：实验想法（Idea-First）与 Markdown 方案（Doc-First）双模式收敛、实时服务对齐、静态/OFAT/引擎规则预检、套件真实度控制（ISL/OSL 方差、`/tokenize` 校准与按阶段 `COMPARABILITY_CALIBRATION_MISMATCH` 可比性诊断、雪球上下文模式）、`DRAFT` 创建/事后聚合（个人 Token 可用；后续变更限创建人或管理员）及预检/门禁/记分卡/Finals/发布回滚 | 单实验规划（转 `inferbench-loadgen`）、节点纳管（转 `inferbench-fleet`） |
| **`inferbench-observability`** | 可观测性 | `.agents/skills/inferbench-observability/SKILL.md` | **全栈可观测性与离线镜像**：集群总览、单卡矩阵、降采样遥测（`raw`/`1m`/`15m`）、15s 滑窗进度、脱敏进程指纹、采样器启停、告警事件，以及 `inferbench.mirror.v2` 导出、Upload-Once 导入、隔离查询与双快照对比 | 拓扑拼接、本地证据仓入库判分 |
| **`inferbench-topology`** | 拓扑发现 | `.agents/skills/inferbench-topology/SKILL.md` | **自动推理拓扑图与服务治理**：硬件互连/NUMA、K8s 与多端口 PID 聚合、SGLang/vLLM/MindIE 并行与 PD 角色解析、逻辑服务管理、Union-Find 全局图、revision 变更审计与离线镜像只读拓扑查询 | SSH 部署、实时/离线遥测曲线与镜像导入导出 |
| **`inferbench-qa`** | 质量门禁 | `.agents/skills/inferbench-qa/SKILL.md` | **构建、门禁与故障分诊**：`ruff` + 回归单测、canonical 两阶段 `build-kit --artifact-profile agent` → `installer` 构建、默认 8 个发行资产（启用 macOS 后 9 个）校验、双向 QEMU/Docker 异构交付、`ErrorEnvelope` 与外部引擎失败分诊、防黑洞等待（`<= 95s`）与本地 K8s 仿真 | 替代人工确认实验计划、性能/并发指标口径复核（转 `inferbench-loadgen`） |
| **`inferbench-analysis`** | 离线分析 | `.agents/skills/inferbench-analysis/SKILL.md` | **证据仓与离线分析**：`quarantine/` 与 `vault/` 物理分离、SQLite WAL 不可变修订、S0 审计、统一 500 题智能判分、TP4 H1–H6 分诊、`warehouse inspect`/`backup`、`evidence verify` 与 `tuning-evidence-publication/v2`（≤16 KiB）；兼容 `inferbench.mirror.v2` 与旧 `handback_v2` | 在线发起压测、节点管理、周报台账直写、导出快照口径与失败归因（分别转 loadgen/qa） |

每个 Skill 均采用渐进披露结构：`SKILL.md`（精简操作手册）+ `agents/openai.yaml`（统一中文界面元信息与默认提示词）+ `references/*.md`（深度参数、契约与排障速查）。

### 1.1 安装与初始化技能闭环

`inferbench-operator` 负责把任何用户场景路由到唯一主责 Skill；`inferbench-init` 是 Day-0 安装/初始化/升级/回滚的唯一入口，覆盖「环境 → 安装包 → 角色 → 托管方式」四问决策，并通过 [`.agents/skills/inferbench-init/references/installation-scenario-matrix.md`](../../../.agents/skills/inferbench-init/references/installation-scenario-matrix.md) 把全部官方发行物映射到初始化命令、验收门禁与回滚边界。

- **Linux 生产**：两架构 `inferbench-installer-<arch>-<version>-<date>.tar.gz` 统一安装包（`--mode all|control|agent`，每个内嵌另一架构完整 Agent）与两架构完整独立 `inferbench-agent-<arch>-<version>-<date>.tar.gz`（均可单独安装，同架构 Agent 字节与对应 installer 内嵌副本一致；Control 安装时另由完整 payload 现场导出本机架构 Agent 归档，版本号/日期与内嵌包一致）；支持 systemd / process / none 托管、非 root 自定义目录、容器与 K8s。Release 不发布 legacy offline-kit、独立 control 归档或 `.run`。
- **异构节点纳管**：Control installer 安装后自动校验并预置 x86_64 + aarch64 两个完整 Agent 到 `agent-packages` 目录，每架构 Control→另一架构 Agent 可直接部署；`--mode all` 仍只启动控制面本机 Agent，每个远程算力节点由 `inferbench-fleet` 通过 `GET /v1/nodes/agent-packages` / `POST /v1/nodes/ssh-test` / `POST /v1/nodes/deploy-agent`（传目标 `arch` 与可达 `control_url`）/ `POST /v1/nodes/bootstrap-command` 逐个纳管，普通路径无需上传；仅替换种子时上传完整独立 Agent。独立 Agent 安装也会生成 `dsh-client.env`（`0640`，支持 `--dsh-group`）。
- **Python 集成**：wheel/sdist 与 `[control]` / `[agent]` / `[analysis]` / `[dev]` extras 由 `inferbench-init` 路径 C 覆盖，但不承诺气隙全功能或 `doctor --strict` 6/6。
- **Apple Silicon macOS**：`inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`（路径 E），携带 5 个 Skills（`inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology`）与 `.agents/AGENTS.md`，做离线分析与 Docker Desktop 本机 K8s 仿真宿主；不提供原生控制面、`.run` 或 launchd/systemd。
- **发行验证**：`inferbench-qa` 的 `release-assets-and-verification.md` 逐包列明默认 8 个 Release 资产（wheel、sdist、`inferbench-agent-skills-<version>.zip`、两架构 installer、两架构完整 Agent、`SHA256SUMS`）及 `BUILD_MACOS_RELEASE=true` 可选启用的 macOS 分析包（启用后共 9 个）的平台、用途与验收命令；GitHub CI 分两阶段构建原生架构 Agent/installer，验证内嵌另一架构完整 Agent 的原始字节，并以真实 Docker 执行 all-in-one、SSH 逐节点部署、独立 Agent 与双向 QEMU 异构 Control→Agent，直到所有节点 `online` 且两端 `doctor --strict` PASS。

## 2. 远程 Agent 接入与个人 Token

控制面直接分发 skills 与工具契约（全部受个人 Token 保护，无凭据泄漏）：

| 端点 | 说明 |
|---|---|
| `GET /v1/agent/manifest` | 服务版本、协议、`content_sha256`/`bundle_digest`/`etag`、skills 索引（含每技能 `sha256`）、`files_sha256` 与 `sync` 元信息（支持 `If-None-Match` → `304`） |
| `GET /v1/agent/agents-md` | 当前 Control Plane 分发的运行时 AGENTS.md 内容（源 `.agents/AGENTS.md`） |
| `GET /v1/agent/skills/{name}` | 单个 skill 的 `SKILL.md`、`agents/openai.yaml` 与 `references/` 内容 |
| `GET /v1/agent/tool-contract` | `tool_contract.json` 全量 119 工具契约 |
| `GET /v1/agent/bundle` | 运行时 `AGENTS.md`、全部 11 个 skills、`tool_contract.json` 与 `manifest.json` 的纯文本 zip 包（带版本号文件名、`ETag`/`If-None-Match` → `304`） |

### 2.0 版本感知与自动同步协议

- **服务端真源（零新增路由）**：`routes_agent.py` 对 `AGENTS.md`、`inferbench-*/**` 与 `tool_contract.json` 计算确定性 `content_sha256` 与 `bundle_digest`（含 `version` + `protocol_version` + `content_sha256`），基于 `stat_key`（路径 + `mtime_ns` + `size`）做线程安全内存快照缓存，并对高频 `/v1/*` 中间件响应头维护 2s TTL 缓存（`/v1/agent/manifest|bundle` 刷新时联动更新，另导出 `invalidate_skills_snapshot_cache()`）；全部 `/v1/*` 响应头统一附带 `X-InferBench-Version`、`X-InferBench-Protocol-Version` 与 `X-InferBench-Skills-Digest`（及 `X-InferBench-Bundle-Digest`）。
- **零 CLI 自更新与 CLI 对齐**：随 Skills 包分发的纯标准库脚本 `.agents/skills/inferbench-onboarding/scripts/sync_skills.py`（兼容 Python 3.8+、零 `inferbench` 依赖、禁止命令行 `--token`）与本地 CLI `inferbench skills status|sync`（拆分为 `skills_inspect.py` + `skills_sync.py`）提供一致的版本/指纹比较、SemVer 升降级判定、`If-None-Match` `304` 零流量跳过、跨进程 `fcntl.flock` 排他锁、流式 ZIP 配额（≤512 文件 / 单文件 ≤4 MiB / 总量 ≤32 MiB）、SHA-256 验签、外部 symlink 保护、废弃 `inferbench-*` 清理、工作区托管 `AGENTS.md` 漂移检测与非托管防覆盖、源码仓库防覆盖、`--best-effort` 断网跳过（不吞掉鉴权/验签错误）及异常原子回滚。
- **启动门禁与热重载**：Agent 在会话启动或控制面原地升级后比对本地 `manifest.json` 与服务端响应头/`/v1/agent/manifest`；不匹配时自动同步并重读更新后的 `AGENTS.md`、目标 `SKILL.md` 与 `tool_contract.json`。

认证头支持 `X-Cluster-Token: <token>` 与 `Authorization: Bearer <token>`；`X-Actor` 仅表示 `human` / `dsh_agent` / `scheduler`。控制面按 Token 解析显示名并写入 `experiments.owner_name`、`plan_targets.owner_name`、`leases.owner_name` 与事件 `actor_name`。

- **个人 Token**：`INFERBENCH_TOKEN` 是使用者个人 Token 的首选环境变量；CLI 优先级为显式 `--token-file`（`--cluster-token` 仅兼容）→ `INFERBENCH_TOKEN`（环境变量 → env 文件）→ `INFERBENCH_CLUSTER_TOKEN`（仅进程环境变量）。共享 `dsh-client.env` 不写入管理员 Token。
- **管理员/服务 Token 与权限分层**：`INFERBENCH_CLUSTER_TOKEN` 保留给管理员与 Control Plane → Node Agent 认证；普通使用者不要复用。**35 个 `admin_only_tools`**（用户管理、节点纳管/部署/注册码/OTA/删除、手工服务增删改与 `rediscover`、拓扑强制刷新、采样器启停、控制面与节点升级）仅接受管理员 Token（`is_admin=true` 或 `INFERBENCH_CLUSTER_TOKEN`）；**17 个 `owner_or_admin_tools`**（`confirm_experiment`、`abort_experiment`、`activate_mirror_batch`、`delete_mirror_batch` 及 13 个 Study 生命周期变更工具）仅限创建人/导入者或管理员。`sync_services`、`create_study` 与 `aggregate_study` 接受普通个人 Token。显示名必须唯一且不能与管理员显示名相同。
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

路线 `/v1/studies` 与 `/v1/scoring-presets` 提供 23 个 HTTP 工具。其中 **10 个工具**（`list_studies`、`get_study`、`validate_study`、`list_study_waivers`、`list_scoring_presets`、`get_study_scorecard`、`simulate_study_scorecard`、`get_study_arm_trace`、`create_study`、`aggregate_study`）接受普通个人 Token；其余 **13 个生命周期变更工具**采用 **Owner-or-Admin** 权限（仅 Study 创建人或管理员可操作）。写操作支持 `If-Match` 乐观锁、`X-Actor` 审计归属，异步动作返回 `job_id`；`POST /v1/studies` 的 `validate` 标记同时支持 **JSON body**（`{"validate": true}`）与 query 参数。`confirm` 启动 `StudyScheduler` 自动调度，`resume` 支持 `confirm_mode="live_reprobe"` 免手抄切臂、`gate_token` 回调与对象数组 `approved_wave_arms`；`get_study` 返回 `paused_reason` 与 `adoption_portal_configured`；`scorecard` 支持 Scorecard v2 无秩反转锚定效用打分（6 大场景预设、动态 Goodput SLO、Holm-Bonferroni 校正、6 类裁决、4 级证据等级）及 3 级 CI 与按原子分解，并可通过 `POST /v1/studies/{study_id}/scorecard/simulate` 做无状态只读 What-If 试算。定向导出 `inferbench.mirror.v2` 后，可通过 `/v1/mirrors/batches/{batch_id}/studies*` 在隔离只读库查阅冻结对照报告。`inferbench study ...` 保留为本地直接操作入口，远程统一走 `/v1/studies` HTTP API。

## 3. Web UI 视图（含 `#offline` 工作台）↔ Agent-First 并行对照

| Web UI 视图（分组） | 主责 Skills | 代表性 HTTP API 工具 |
|---|---|---|
| `overview`（总览） | `inferbench-operator` / `inferbench-observability` / `inferbench-init` | `health`、`get_observability_overview`、`list_nodes`、`list_experiments`、`list_observability_events`、`get_upgrade_readiness`、`list_installer_packages`、`upload_installer_package`、`delete_installer_package`、`start_platform_upgrade`、`get_platform_upgrade_status` |
| `compose`（单次压测 · 实验评测） | `inferbench-loadgen` / `inferbench-operator` | `list_atoms`、`probe_node_models`、`compose_experiment`、`plan_experiment` |
| `studies`（A/B/N 对照 · 实验评测） | `inferbench-study` / `inferbench-operator` | `/v1/studies` 与 `/v1/scoring-presets` 系列 23 个工具（完整权限与字段见第 5.1 节与 `tool_contract.json`） |
| `runs`（实验记录 · 实验评测） | `inferbench-operator` / `inferbench-observability` / `inferbench-qa` | `list_experiments`、`get_experiment`、`confirm_experiment`、`abort_experiment`、`get_run`、`get_run_environment`、`get_run_telemetry`、`get_job`、`wait_job`、`create_export`、`get_export`、`download_export` |
| `nodes`（算力节点 · 算力资源） | `inferbench-fleet` / `inferbench-observability` / `inferbench-init` | `list_nodes`、`register_node`、`probe_node_models`、`collect_preflight`、`get_bootstrap_command`、`list_agent_packages`、`upload_agent_package`、`test_node_ssh`、`deploy_node_agent`、`get_node_agent_deploy`、`cancel_node_agent_deploy`、`create_enrollment_code`、`list_enrollment_codes`、`revoke_enrollment_code`、`delete_node`、`plan_agent_upgrades`、`create_upgrade_rollout`、`list_upgrade_rollouts`、`get_upgrade_rollout`、`upgrade_rollout_action`、`get_node_observability`、`get_node_telemetry`、`probe_node_processes`、`start_node_sampler`、`stop_node_sampler`、`flush_node_cache` |
| `services`（推理服务 · 算力资源） | `inferbench-topology` / `inferbench-operator` | `list_services`、`get_service`、`create_service`、`update_service`、`delete_service`、`sync_services`、`rediscover_service`、`flush_service_cache` |
| `topology`（集群拓扑 · 算力资源） | `inferbench-topology` | `get_global_topology`、`list_topology_changes`、`refresh_all_topologies`、`get_node_topology`、`refresh_node_topology` |
| `activity`（实时动态 · 观测审计） | `inferbench-observability` / `inferbench-topology` / `inferbench-qa` | `list_observability_events`、`list_topology_changes`、`get_job` |
| `#offline`（集中式离线工作台） | `inferbench-observability` / `inferbench-topology` / `inferbench-analysis` / `inferbench-operator` | `list_mirrors`、`create_export`、`import_snapshot`、`commit_mirror_import`、`delete_mirror_stage`、`list_mirror_batches`、`activate_mirror_batch`、`delete_mirror_batch`、`compare_mirror_batches`、`get_mirror_*`、`list_mirror_*`、`list_mirror_studies`、`get_mirror_study`、`get_mirror_study_scorecard`、`query_mirror_instance_*` |

## 4. 端到端协作流

```text
用户自然语言请求（完全脱离 Web UI）
  │
  ▼
inferbench-operator（Agent-First 主控编排）
  ├─ 0. Day-0 选包、初始化与体检 ──► inferbench-init（installer / 完整 Agent / wheel / 源码 / macOS 分析包）
  ├─ 1. 节点入网与健康治理 ─────────► inferbench-fleet（agent-packages / ssh-test / deploy-agent / bootstrap / OTA）
  ├─ 2. 拓扑与变更审计 ─────────────► inferbench-topology（refresh-all / global / changes / services）
  ├─ 3. 双模四引擎选型与规划 ───────► inferbench-loadgen（GET /v1/catalog/atoms + POST /v1/experiments/compose|plan）
  ├─ 4. [硬门禁] 展示阶段矩阵与 warnings，等待人工显式确认
  ├─ 5. 确认后无人值守执行 ─────────► POST /v1/experiments/{id}/confirm + GET /v1/jobs/{id}/wait?max_wait=90
  ├─ 6. 实时观测与压测护航 ─────────► inferbench-observability（overview / run-telemetry / node-obs / events）
  ├─ 7. 按范围异步导出脱敏镜像 ─────► POST /v1/mirrors/export?async=true + get_export + download_export
  ├─ 8. 离线镜像导入/分析与 v2 发布 ► inferbench-observability/topology（隔离只读分析）+ inferbench-analysis（证据仓/v2 摘要）
  └─ 9. 异常分诊 / 构建 / 回归 ─────► inferbench-qa（ErrorEnvelope / build-kit / verify-k8s.sh）
```

## 5. 工具契约（119 个工具全量映射）

`inferbench/interfaces/dsh_skills/tool_contract.json` 定义 **109 个 `tools` + 10 个 `node_deploy_tools` = 119 个工具**，全部带 `method`/`path`/`skill` 字段（无 `cli_subcommand` / `cli_wrapper`），由 `tests/inferbench/test_agent_skills_sync.py` 强制守护与 Control API 路由源码及实时鉴权 100% 同步。

### 5.1 `tools`（109 个）

| 工具名 | HTTP | 权限 | 归属 Skill |
|---|---|---|---|
| `health` | `GET /v1/health` | 个人 Token | `inferbench-init` |
| `get_me` | `GET /v1/me` | 个人 Token | `inferbench-onboarding` |
| `list_users` | `GET /v1/users` | 管理员 | `inferbench-admin` |
| `create_user` | `POST /v1/users` | 管理员 | `inferbench-admin` |
| `rotate_user_token` | `POST /v1/users/{user_id}/rotate-token` | 管理员 | `inferbench-admin` |
| `disable_user` | `POST /v1/users/{user_id}/disable` | 管理员 | `inferbench-admin` |
| `enable_user` | `POST /v1/users/{user_id}/enable` | 管理员 | `inferbench-admin` |
| `delete_user` | `DELETE /v1/users/{user_id}` | 管理员 | `inferbench-admin` |
| `list_nodes` | `GET /v1/nodes` | 个人 Token | `inferbench-fleet` |
| `register_node` | `POST /v1/nodes/register` | 管理员 | `inferbench-fleet` |
| `probe_node_models` | `GET /v1/nodes/{node_id}/models` | 个人 Token | `inferbench-fleet` |
| `collect_preflight` | `POST /v1/nodes/{node_id}/preflight` | 个人 Token | `inferbench-fleet` |
| `get_bootstrap_command` | `POST /v1/nodes/bootstrap-command` | 管理员 | `inferbench-fleet` |
| `list_atoms` | `GET /v1/catalog/atoms` | 个人 Token | `inferbench-loadgen` |
| `compose_experiment` | `POST /v1/experiments/compose` | 个人 Token | `inferbench-loadgen` |
| `list_experiments` | `GET /v1/experiments` | 个人 Token | `inferbench-operator` |
| `plan_experiment` | `POST /v1/experiments/plan` | 个人 Token | `inferbench-operator` |
| `get_experiment` | `GET /v1/experiments/{experiment_id}` | 个人 Token | `inferbench-operator` |
| `confirm_experiment` | `POST /v1/experiments/{experiment_id}/confirm` | 本人/管理员 | `inferbench-operator` |
| `abort_experiment` | `POST /v1/experiments/{experiment_id}/abort` | 本人/管理员 | `inferbench-operator` |
| `get_run` | `GET /v1/runs/{run_id}` | 个人 Token | `inferbench-operator` |
| `get_run_environment` | `GET /v1/runs/{run_id}/environment` | 个人 Token | `inferbench-operator` |
| `get_run_telemetry` | `GET /v1/runs/{run_id}/telemetry` | 个人 Token | `inferbench-observability` |
| `get_observability_overview` | `GET /v1/observability/overview` | 个人 Token | `inferbench-observability` |
| `get_node_observability` | `GET /v1/nodes/{node_id}/observability` | 个人 Token | `inferbench-observability` |
| `get_node_telemetry` | `GET /v1/nodes/{node_id}/telemetry` | 个人 Token | `inferbench-observability` |
| `probe_node_processes` | `GET /v1/nodes/{node_id}/processes` | 个人 Token | `inferbench-observability` |
| `list_observability_events` | `GET /v1/observability/events` | 个人 Token | `inferbench-observability` |
| `start_node_sampler` | `POST /v1/nodes/{node_id}/telemetry/sampler/start` | 管理员 | `inferbench-observability` |
| `stop_node_sampler` | `POST /v1/nodes/{node_id}/telemetry/sampler/stop` | 管理员 | `inferbench-observability` |
| `get_node_topology` | `GET /v1/nodes/{node_id}/topology` | 个人 Token | `inferbench-topology` |
| `refresh_node_topology` | `POST /v1/nodes/{node_id}/topology/refresh` | 管理员 | `inferbench-topology` |
| `get_global_topology` | `GET /v1/topology/global` | 个人 Token | `inferbench-topology` |
| `list_topology_changes` | `GET /v1/topology/changes` | 个人 Token | `inferbench-topology` |
| `refresh_all_topologies` | `POST /v1/topology/refresh-all` | 管理员 | `inferbench-topology` |
| `get_job` | `GET /v1/jobs/{job_id}` | 个人 Token | `inferbench-operator` |
| `wait_job` | `GET /v1/jobs/{job_id}/wait` | 个人 Token | `inferbench-operator` |
| `create_export` | `POST /v1/mirrors/export` | 个人 Token | `inferbench-operator` |
| `get_export` | `GET /v1/mirrors/exports/{export_id}` | 个人 Token | `inferbench-operator` |
| `download_export` | `GET /v1/mirrors/exports/{export_id}/download` | 个人 Token | `inferbench-operator` |
| `import_snapshot` | `POST /v1/mirrors/import/stage` | 个人 Token | `inferbench-operator` |
| `list_mirrors` | `GET /v1/mirrors` | 个人 Token | `inferbench-operator` |
| `commit_mirror_import` | `POST /v1/mirrors/import/commit` | 个人 Token | `inferbench-operator` |
| `delete_mirror_stage` | `DELETE /v1/mirrors/import/stage/{staged_token}` | 个人 Token | `inferbench-operator` |
| `list_mirror_batches` | `GET /v1/mirrors/batches` | 个人 Token | `inferbench-operator` |
| `get_mirror_batch` | `GET /v1/mirrors/batches/{batch_id}` | 个人 Token | `inferbench-operator` |
| `activate_mirror_batch` | `POST /v1/mirrors/batches/{batch_id}/activate` | 本人/管理员 | `inferbench-operator` |
| `delete_mirror_batch` | `DELETE /v1/mirrors/batches/{batch_id}` | 本人/管理员 | `inferbench-operator` |
| `query_mirror_instance_metrics` | `GET /v1/mirrors/batches/{batch_id}/metrics/instances` | 个人 Token | `inferbench-analysis` |
| `query_mirror_instance_series` | `GET /v1/mirrors/batches/{batch_id}/metrics/instances/series` | 个人 Token | `inferbench-analysis` |
| `list_services` | `GET /v1/services` | 个人 Token | `inferbench-topology` |
| `get_service` | `GET /v1/services/{service_id}` | 个人 Token | `inferbench-topology` |
| `create_service` | `POST /v1/services` | 管理员 | `inferbench-topology` |
| `update_service` | `PATCH /v1/services/{service_id}` | 管理员 | `inferbench-topology` |
| `delete_service` | `DELETE /v1/services/{service_id}` | 管理员 | `inferbench-topology` |
| `sync_services` | `POST /v1/services/sync` | 个人 Token | `inferbench-topology` |
| `rediscover_service` | `POST /v1/services/{service_id}/rediscover` | 管理员 | `inferbench-topology` |
| `flush_service_cache` | `POST /v1/services/{service_id}/flush-cache` | 个人 Token | `inferbench-operator` |
| `flush_node_cache` | `POST /v1/nodes/{node_id}/flush-cache` | 个人 Token | `inferbench-operator` |
| `create_study` | `POST /v1/studies` | 个人 Token | `inferbench-study` |
| `aggregate_study` | `POST /v1/studies/aggregate` | 个人 Token | `inferbench-study` |
| `list_studies` | `GET /v1/studies` | 个人 Token | `inferbench-study` |
| `get_study` | `GET /v1/studies/{study_id}` | 个人 Token | `inferbench-study` |
| `patch_study` | `PATCH /v1/studies/{study_id}` | 创建人/管理员 | `inferbench-study` |
| `validate_study` | `POST /v1/studies/{study_id}/validate` | 个人 Token | `inferbench-study` |
| `preflight_study_arm` | `POST /v1/studies/{study_id}/arms/{arm_ref}/preflight` | 创建人/管理员 | `inferbench-study` |
| `confirm_study` | `POST /v1/studies/{study_id}/confirm` | 创建人/管理员 | `inferbench-study` |
| `resume_study` | `POST /v1/studies/{study_id}/resume` | 创建人/管理员 | `inferbench-study` |
| `retry_study_arm` | `POST /v1/studies/{study_id}/arms/{arm_ref}/retry` | 创建人/管理员 | `inferbench-study` |
| `skip_study_arm` | `POST /v1/studies/{study_id}/arms/{arm_ref}/skip` | 创建人/管理员 | `inferbench-study` |
| `abort_study` | `POST /v1/studies/{study_id}/abort` | 创建人/管理员 | `inferbench-study` |
| `record_study_waiver` | `POST /v1/studies/{study_id}/waivers` | 创建人/管理员 | `inferbench-study` |
| `list_study_waivers` | `GET /v1/studies/{study_id}/waivers` | 个人 Token | `inferbench-study` |
| `list_scoring_presets` | `GET /v1/scoring-presets` | 个人 Token | `inferbench-study` |
| `get_study_scorecard` | `GET /v1/studies/{study_id}/scorecard` | 个人 Token | `inferbench-study` |
| `simulate_study_scorecard` | `POST /v1/studies/{study_id}/scorecard/simulate` | 个人 Token | `inferbench-study` |
| `select_study_winner` | `POST /v1/studies/{study_id}/tracks/{track_ref}/select-winner` | 创建人/管理员 | `inferbench-study` |
| `assemble_study_finals` | `POST /v1/studies/{study_id}/finals` | 创建人/管理员 | `inferbench-study` |
| `start_study_s4` | `POST /v1/studies/{study_id}/s4` | 创建人/管理员 | `inferbench-study` |
| `promote_study` | `POST /v1/studies/{study_id}/promote` | 创建人/管理员 | `inferbench-study` |
| `rollback_study` | `POST /v1/studies/{study_id}/rollback` | 创建人/管理员 | `inferbench-study` |
| `get_study_arm_trace` | `GET /v1/studies/{study_id}/arms/{arm_ref}/trace` | 个人 Token | `inferbench-study` |
| `plan_agent_upgrades` | `GET /v1/nodes/upgrade-plan` | 管理员 | `inferbench-fleet` |
| `create_upgrade_rollout` | `POST /v1/nodes/upgrade-rollouts` | 管理员 | `inferbench-fleet` |
| `list_upgrade_rollouts` | `GET /v1/nodes/upgrade-rollouts` | 管理员 | `inferbench-fleet` |
| `get_upgrade_rollout` | `GET /v1/nodes/upgrade-rollouts/{rollout_id}` | 管理员 | `inferbench-fleet` |
| `upgrade_rollout_action` | `POST /v1/nodes/upgrade-rollouts/{rollout_id}/{action}` | 管理员 | `inferbench-fleet` |
| `get_upgrade_readiness` | `GET /v1/system/upgrade-readiness` | 管理员 | `inferbench-init` |
| `list_installer_packages` | `GET /v1/system/installer-packages` | 管理员 | `inferbench-init` |
| `upload_installer_package` | `POST /v1/system/installer-packages/upload` | 管理员 | `inferbench-init` |
| `delete_installer_package` | `DELETE /v1/system/installer-packages/{filename}` | 管理员 | `inferbench-init` |
| `start_platform_upgrade` | `POST /v1/system/platform-upgrade` | 管理员 | `inferbench-init` |
| `get_platform_upgrade_status` | `GET /v1/system/platform-upgrade/status` | 管理员 | `inferbench-init` |
| `compare_mirror_batches` | `GET /v1/mirrors/compare` | 个人 Token | `inferbench-observability` |
| `get_mirror_overview` | `GET /v1/mirrors/batches/{batch_id}/overview` | 个人 Token | `inferbench-observability` |
| `list_mirror_nodes` | `GET /v1/mirrors/batches/{batch_id}/nodes` | 个人 Token | `inferbench-observability` |
| `get_mirror_node_observability` | `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/observability` | 个人 Token | `inferbench-observability` |
| `get_mirror_node_telemetry` | `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/telemetry` | 个人 Token | `inferbench-observability` |
| `list_mirror_services` | `GET /v1/mirrors/batches/{batch_id}/services` | 个人 Token | `inferbench-observability` |
| `get_mirror_service` | `GET /v1/mirrors/batches/{batch_id}/services/{service_id}` | 个人 Token | `inferbench-observability` |
| `get_mirror_service_telemetry` | `GET /v1/mirrors/batches/{batch_id}/services/{service_id}/telemetry` | 个人 Token | `inferbench-observability` |
| `get_mirror_global_topology` | `GET /v1/mirrors/batches/{batch_id}/topology/global` | 个人 Token | `inferbench-topology` |
| `get_mirror_node_topology` | `GET /v1/mirrors/batches/{batch_id}/nodes/{node_id}/topology` | 个人 Token | `inferbench-topology` |
| `list_mirror_topology_changes` | `GET /v1/mirrors/batches/{batch_id}/topology/changes` | 个人 Token | `inferbench-topology` |
| `list_mirror_events` | `GET /v1/mirrors/batches/{batch_id}/events` | 个人 Token | `inferbench-observability` |
| `list_mirror_linked_experiments` | `GET /v1/mirrors/batches/{batch_id}/linked-experiments` | 个人 Token | `inferbench-observability` |
| `list_mirror_studies` | `GET /v1/mirrors/batches/{batch_id}/studies` | 个人 Token | `inferbench-observability` |
| `get_mirror_study` | `GET /v1/mirrors/batches/{batch_id}/studies/{study_id}` | 个人 Token | `inferbench-observability` |
| `get_mirror_study_scorecard` | `GET /v1/mirrors/batches/{batch_id}/studies/{study_id}/scorecard` | 个人 Token | `inferbench-observability` |

### 5.2 `node_deploy_tools`（10 个，HTTP / Web UI 双轨可用）

| 工具名 | HTTP | 权限 | 归属 Skill |
|---|---|---|---|
| `list_agent_packages` | `GET /v1/nodes/agent-packages` | 个人 Token | `inferbench-fleet` |
| `upload_agent_package` | `POST /v1/nodes/agent-packages/upload` | 管理员 | `inferbench-fleet` |
| `test_node_ssh` | `POST /v1/nodes/ssh-test` | 管理员 | `inferbench-fleet` |
| `deploy_node_agent` | `POST /v1/nodes/deploy-agent` | 管理员 | `inferbench-fleet` |
| `get_node_agent_deploy` | `GET /v1/nodes/deploy-agent/{deploy_id}` | 个人 Token | `inferbench-fleet` |
| `cancel_node_agent_deploy` | `POST /v1/nodes/deploy-agent/{deploy_id}/cancel` | 管理员 | `inferbench-fleet` |
| `create_enrollment_code` | `POST /v1/nodes/enrollment-codes` | 管理员 | `inferbench-fleet` |
| `list_enrollment_codes` | `GET /v1/nodes/enrollment-codes` | 管理员 | `inferbench-fleet` |
| `revoke_enrollment_code` | `DELETE /v1/nodes/enrollment-codes/{code_id}` | 管理员 | `inferbench-fleet` |
| `delete_node` | `DELETE /v1/nodes/{node_id}` | 管理员 | `inferbench-fleet` |

> **SSH 凭据安全约定**：调用 `POST /v1/nodes/ssh-test` 与 `POST /v1/nodes/deploy-agent` 时，可选的 `ssh_password` 留空则使用控制机默认 SSH 密钥/agent 登录（`BatchMode=yes`）；提供密码时须写入临时 `0600` JSON 文件并通过 `curl --data-binary @file` 发送，优先尝试密钥认证后再回退临时 `SSH_ASKPASS`。密码不进入 argv、SQLite、SSE 或 HTTP 响应。

> **开箱与统一打包约定**：`OfflineKitBuilder` 将全部 11 个技能、完整离线分析与证据仓模块、本总览、`tool_contract.json`、运行时指南 `.agents/AGENTS.md` 与 `QUICKSTART.md` 一并打入 canonical 统一 installer 和两个完整独立 Agent。两阶段 `--artifact-profile agent` → `--artifact-profile installer --embedded-agent-archive <opposite>=<path>` 将另一架构完整 Agent 原始字节嵌入 installer 并写 `agent-packages/SHA256SUMS`；Control 安装自动预置两架构完整 Agent，支持双向异构交付。`inferbench-service <control|agent> start|stop|restart|status|logs` 统一管理 systemd 与纯进程模式；`inferbench doctor --strict` 校验全部 6 项就绪指标（`python_runtime` / `core_dependencies` / `client_env` / `skills_and_contract` / `external_toolchains` / `control_plane`）。面向 Apple Silicon 的 `build-analysis-bundle` 另行产出 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`：内嵌 macOS ARM64 Python 运行时、`pydantic`/`jinja2`、`bin/inferbench`、`.agents/AGENTS.md`、`inferbench-analysis`、`inferbench-loadgen`、`inferbench-observability`、`inferbench-qa`、`inferbench-topology` 5 个技能与 `deploy/k8s/`，仅用于离线分析和本机 K8s 仿真宿主。

## 6. 体系级共享红线

1. **先确认后执行**：任何实验调用 `POST /v1/experiments/{id}/confirm` 前必须展示完整阶段矩阵、预估耗时与 `warnings` 并获人工确认。
2. **服务器无固定角色**：角色、模型与端口一律以实时 `nodes` / `models` / `topology/global` 或最新 S0 采集为准。
3. **防黑洞等待**：`wait_job` 与 `deploy-agent` 状态轮询单次硬上限 `95s`，单回合累计轮询 `<= 100s`。
4. **隐私与凭据脱敏**：严禁存储/回显 Token、SSH 口令或私钥；逐请求追踪严禁落盘 256K 原始 prompt 正文。
5. **写入主权单向流动**：Control Plane 是原始实验事实唯一 SSOT，离线分析与证据仓仅只读导出归档并写派生结果与 `tuning-evidence-publication/v2`。
