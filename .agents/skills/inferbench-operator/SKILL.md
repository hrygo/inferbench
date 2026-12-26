---
name: inferbench-operator
description: InferBench Agent-First 主控编排与跨技能路由入口（与 Web UI 100% 并行）。在完全脱离 UI 执行多节点 LLM 推理压测规划、两阶段人工确认后无人值守闭环、任务续接、脱敏 handback 导出及跨技能路由时使用；已有实验导出快照的事后并发/吞吐/延迟口径复核与运行失败归因须组合 `inferbench-loadgen`（指标口径）+ `inferbench-qa`（失败分诊），需入库/判分时叠加 `inferbench-analysis`；初始化、节点部署、发压路由、实时观测、拓扑图、离线分析与质量门禁分别委托给对应专家技能。
---

# InferBench 主控编排（Agent-First 入口）

`inferbench-operator` 是 InferBench 脱离 Web UI 的统一操作入口。所有执行面动作均通过 Control Plane HTTP API 发起；本机已安装 CLI 时可用 `inferbench api ...` 作为等价快捷方式（自动加载 `/etc/inferbench/dsh-client.env`，优先级：显式 `--token-file` → 进程环境变量 → env 文件；管理员 `INFERBENCH_CLUSTER_TOKEN` 仅从进程环境读取）。

> **远程执行（任意 Agent，无需本机 CLI）**：只需 Control Plane 地址 `INFERBENCH_CONTROL_URL` 和**使用者自己的个人 Token** `INFERBENCH_TOKEN`。HTTP 请求带 `X-Cluster-Token: $INFERBENCH_TOKEN`（或 `Authorization: Bearer $INFERBENCH_TOKEN`）与 `X-Actor: dsh_agent`；控制面按 Token 解析显示名，归属实验创建人、规划占用与租约。先 `GET $INFERBENCH_CONTROL_URL/v1/agent/manifest` 发现 skills 与契约，完整工具见 `/v1/agent/tool-contract` 或 `/openapi.json`。`INFERBENCH_CLUSTER_TOKEN` 仅用于管理员与 Control Plane → Node Agent 服务认证，普通使用者不要使用。

## 1. 1+10 技能闭环路由表

先判定用户意图与目标环境，再路由到对应技能；每个场景都必须落到「执行 → 验收 → 下一跳」的闭环，不允许停在「脚本已跑完」而无验收证据。

| 用户意图 / 场景 | 路由技能 | 闭环出口 |
|---|---|---|
| 新用户/非管理员首次零 CLI 接入：`inferbench-agent-skills.zip` 解压、`client.env`（`0600`）环境变量配置与 `GET /v1/me` 角色核验 | `$inferbench-onboarding` | `GET /v1/me` 返回身份与角色并按角色进入对应业务技能 |
| 管理员用户与个人 Token 生命周期管理：创建/轮换/禁用/启用/删除用户，并将地址、个人 Token 与 `/v1/agent/bundle` 一并交付 | `$inferbench-admin` | 用户状态生效，交付清单可直接在对方环境走通 `$inferbench-onboarding` |
| Day-0 选包与安装、控制面原地升级与回滚：Linux 双架构 canonical 统一 `inferbench-installer-*`（每包内嵌另一架构完整 Agent，支持 `all`/`control`/`agent`）、完整独立 `inferbench-agent-*`、`/v1/system/platform-upgrade`、wheel/sdist、源码开发环境、非 root/自定义目录、容器/K8s 托管、`dsh-client.env`、`doctor --strict` | `$inferbench-init` | `inferbench doctor --strict` 6/6 + `inferbench api health` + 两架构种子 `agent-packages` 均非空；非完整形态按技能内验收表执行 |
| 异构/单节点纳管：Control 自动预置 x86_64+aarch64 完整 Agent 的 `agent-packages`、必要时替换种子、SSH 预检、`deploy-agent`、`bootstrap` 单行命令、心跳/时钟漂移、S0 预检、租约与删节点 | `$inferbench-fleet` | `deploy-status.package_name` 匹配目标架构且 `agent_verified=true`；`inferbench api nodes` 中目标节点 `status == "online"` 且 `clock_skew_ms < 100`，本机 `doctor --strict` PASS |
| Apple Silicon macOS 离线分析包解压、边界确认、本机 Docker Desktop K8s 仿真宿主 | `$inferbench-init`（包初始化）+ `$inferbench-analysis`（分析流程） | `./bin/inferbench --version` + `analyze` / `warehouse` 冒烟；仿真按 `deploy/k8s/` 验收 |
| `remote`/`local_agent` × 四引擎选型、24 Profile / 25 原子 / 8 配方 / 5 预设、离线输入边界 | `$inferbench-loadgen` | 产出可 `plan` 的规格与 `warnings` |
| 已有实验导出快照的事后诊断：逐请求 trace 并发/吞吐/延迟口径复核、warmup/intensity/goodput 核对与 ErrorEnvelope/外部引擎失败归因 | `$inferbench-loadgen`（指标口径）+ `$inferbench-qa`（失败分诊）；需入库/判分时加 `$inferbench-analysis` | 先复算 trace 口径与失败分层，输出脱敏证据表（客户端 in-flight/请求错误 + 服务端 running/queue）与口径复算结果 |
| 多臂 A/B/N 对照实验（Study）：从实验想法或完整实验方案 Markdown 交互式追问并创建 Study、静态校验、切臂门禁、记分卡、Finals 与两阶段采纳/回滚 | `$inferbench-study` | 通过 `study-validate` 的 DRAFT Study 或完整记分卡/采纳结论 |
| 集群总览、单卡矩阵、历史降采样遥测、滑动窗口曲线、脱敏进程指纹、采样器与告警事件，以及算力/服务/拓扑筛选导出（`fleet_mirror`/`unified_bundle`）、统一智能导入（`/v1/offline/import`）、隔离离线镜像查询与双快照对比 | `$inferbench-observability` | 实时指标/事件核对结论或隔离离线镜像分析/对比报告 |
| 硬件互连/NUMA、K8s 与多端口 PID 服务解析、全局 Union-Find 推理拓扑与变更事件，以及离线镜像只读服务/拓扑查询 | `$inferbench-topology` | `topology-global` / `topology-changes` 或离线拓扑证据 |
| 8 资产发行物完整性、回归门禁、canonical `build-kit --artifact-profile agent` 与 `installer` 两阶段构建、内嵌 Agent 原始字节一致与双方向异构交付验收、`ErrorEnvelope` 分诊与本地 K8s 仿真 | `$inferbench-qa` | 门禁日志 + `SHA256SUMS` / manifest / `verify_cross_arch_agent_delivery.sh` / QEMU 容器 E2E 证据 |
| `handback_v2` 解包、Vault/Warehouse 入库、S0/500 题智能判分/TP4 分析与 `tuning-evidence-publication/v2` 发布 | `$inferbench-analysis` | `warehouse inspect` / `evidence verify` / `publication export --dry-run` |

### 安装/初始化场景速判（防止错误路由）

- **Linux 裸机/VM 生产** → `$inferbench-init` 路径 A：`inferbench-installer-<arch>-<version>-<date>.tar.gz`（内嵌另一架构完整 Agent；解压后执行 `deploy/install-inferbench.sh --kit-tar <archive>`，支持 `all`/`control`/`agent`）。气隙独立节点可用路径 B 的完整 `inferbench-agent-<arch>-<version>-<date>.tar.gz`。
- **Python 集成 / CI / 自定义镜像** → `$inferbench-init` 路径 C：wheel/sdist 仅提供 Python 包与 extras（`control`/`agent`/`analysis`/`dev`），不含自带运行时、工具链与 11 个 Skills；不要承诺 `doctor --strict` 6/6。
- **容器 / K8s / 非 root** → `$inferbench-init` 路径 A（`--service-manager process` / `none`、`--install-root`、`--allow-non-root`）；跨 Pod 验收转 `$inferbench-qa` 的 `verify-installer-k8s.sh`。
- **独立/批量/异构算力节点** → Control installer 安装后已自动预置 x86_64 与 aarch64 两个完整 Agent 包；每个远程节点按架构通过 `deploy-agent --arch <target>` 逐个纳管，**普通路径无需上传**；若种子缺失，先修 Control 安装，不要用 upload 掩盖失败。安装包选择/手工加入路由 `$inferbench-init`，SSH 预检/部署/替换种子与租约治理路由 `$inferbench-fleet`；跨节点 `deploy-agent` 必须传 `--target-control-url http://<CONTROL_REACHABLE_IP>:8800`；完整 Agent `.tar.gz` 自动解出 `deploy/bootstrap-agent.sh` 并以 `--kit-tar <archive> --mode agent` 调用。
- **Apple Silicon macOS** → `$inferbench-init` 路径 E 初始化 `inferbench-analysis-macos-arm64-<version>-<date>.tar.gz`，分析与证据仓转 `$inferbench-analysis`；不存在原生 macOS 控制面、Linux installer/Agent 或 launchd/systemd。
- **完整矩阵**：`.agents/skills/inferbench-init/references/installation-scenario-matrix.md`（官方发行物清单 × 环境 × 角色 × 验收 × 回滚）。

## 2. 两阶段执行契约（无 UI 全闭环）

### 阶段一：确认前（体检 → 拓扑核验 → 组合规划）

1. **环境就绪体检**（未初始化、需要升级/回滚或不确定安装包选择时先转 `$inferbench-init`；批量纳管/租约问题转 `$inferbench-fleet`）：
   ```bash
   # 本机已安装 CLI（可选）：
   inferbench doctor --strict
   inferbench api health
   inferbench api nodes

   # 任意 Agent 直接走远程 HTTP（个人 Token）：
   curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/health"
   curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/nodes"
   ```
   核验每个目标节点 `status == "online"`、`arch` 与预期一致、`clock_skew_ms < 100`、`capabilities.external_runners` 与 `listening_ports`。尚未纳管的节点先交 `$inferbench-fleet`（`inferbench api deploy-agent --target-control-url http://<CONTROL_REACHABLE_IP>:8800 --wait` 或 `inferbench api bootstrap`）；每个远程节点必须逐个完成安装。
2. **实时拓扑与模型探活**（严禁靠静态角色假设）：
   ```bash
   inferbench api topology-global
   inferbench api models --node-id <node_id>
   ```
3. **复用优先规划**（25 个内置原子实验 / 11 大类 / 8 套场景配方 / 5 套 `init-spec` 预设）：
   ```bash
   # 本机 CLI（可选）：
   inferbench api atoms
   inferbench api compose --recipe coding_agent_full_suite --node-id <node_id> --model <model> --engine auto
   # 或预览不落库：追加 --preview-only
   # 或使用预设模板（ab | s1_acceptance | intel | tp_quality_probe | long_context）：
   inferbench init-spec --preset s1_acceptance --node-id <node_id> --model <model> --output plan.json
   inferbench api plan --spec-json plan.json

   # 任意 Agent 远程 HTTP 等价写法（预览不落库）：
   curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" "$INFERBENCH_CONTROL_URL/v1/catalog/atoms"
   curl -sS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
     -H "Content-Type: application/json" \
     -d '{"node_id":"<node_id>","recipe_id":"coding_agent_full_suite","model":"<model>","engine":"auto","create_draft":false}' \
     "$INFERBENCH_CONTROL_URL/v1/experiments/compose"
   curl -sS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
     -H "Content-Type: application/json" -d @plan.json \
     "$INFERBENCH_CONTROL_URL/v1/experiments/plan"
   ```
   规划会以共享模式登记目标节点占用，其他用户仍可继续规划同一节点；确认执行时控制面一次性独占计划内全部节点，忙时返回带占用者显示名的冲突并保留草稿。
   8 套场景配方：`quick_onboarding_check`、`coding_agent_full_suite`、`speculative_rollout_gate`、`long_ctx_chunked_tuning`、`production_goodput_sizing`、`reasoning_model_eval`、`soak_24h_unattended`、`pd_disaggregated_tuning`。
4. **硬门禁**：向用户完整展示阶段矩阵（`node_id`、`load_mode`、`engine`、`semantic_scope`、`engine_selection_reason`、`profile`、`model`、`concurrency`、`num_requests`、预估耗时）与 `warnings`（若存在 `semantic_scope=generic` 阶段必须明示其不可判为原子语义 `PASS`），**等待明确人工确认后再执行**。

### 阶段二：确认后（无人值守闭环 → 观测 → 异步导出）

- **交互式回合（网关安全窗口 ≤90s）**：使用 `--total-timeout 90`；若返回 `status: "in_progress"`，按输出的 `resume_cmd` 续接，无需二次确认。无人值守后台任务可设 `--total-timeout 3600`：
  ```bash
  # 本机 CLI（可选）：
  inferbench api run-e2e \
    --experiment-id <exp_id> \
    --expected-version <ver> \
    --idempotency-key <key> \
    --preflight-node <node_id> \
    --output-dir var/handback \
    --total-timeout 90

  # 续接示例：
  inferbench api run-e2e --experiment-id <exp_id> --resume-job-id <job_id> --output-dir var/handback --total-timeout 90

  # 任意 Agent 远程 HTTP 闭环（确认后执行）：
  curl -sS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "X-Actor: dsh_agent" \
    -H "If-Match: <resource_version>" -H "Idempotency-Key: <unique-key>" \
    "$INFERBENCH_CONTROL_URL/v1/experiments/<exp_id>/confirm"
  curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" \
    "$INFERBENCH_CONTROL_URL/v1/jobs/<job_id>/wait?max_wait=90"
  curl -sS -X POST -H "X-Cluster-Token: $INFERBENCH_TOKEN" -H "Content-Type: application/json" \
    -d '{"experiment_ids":["<exp_id>"]}' "$INFERBENCH_CONTROL_URL/v1/exports?async=true"
  curl -sS -H "X-Cluster-Token: $INFERBENCH_TOKEN" -OJ \
    "$INFERBENCH_CONTROL_URL/v1/exports/<export_id>/download"
  ```
- **分步控制与观测**：`confirm --wait --max-wait 90`、`wait --job-id <id> --max-wait 90`、`abort --experiment-id <id>`、`run --run-id <id>`、`run-telemetry --run-id <id> --pad-sec 60`、`run-environment --run-id <id>`、`export --async`、`get-export`、`download-export`、`import-snapshot --file <path>`（支持将导出的 `handback_v2` 快照重新导入任意控制面离线分析）。

### 多臂 Study 编排（委托 `$inferbench-study`；`inferbench study` / `/v1/studies`）

- **交互式设计与声明式创建**：用户给出实验想法或完整 Markdown 方案时路由至 `$inferbench-study` 完成多轮追问与创建；CLI 等价入口为 `inferbench study create -f <study.yaml> --validate`、`inferbench study aggregate --control run:A0 --arm run:B0 --out report.html`；列出/查看用 `inferbench study list` / `show --study <id>`（远程等价 `inferbench api studies` / `study --study-id <id>`）。
- **Preflight 与执行门禁**：`inferbench study preflight --study <id> --arm <ref> [--dry-run]`；`inferbench study run --study <id> --switch-mode manual_gate` 进入 `WAITING_GATE` 时使用打印的 `gate_token` 调用 `inferbench study resume --study <id> --arm <ref> --token <token>`；也支持 `retry-arm` / `skip-arm` / `abort` / `waiver add|list`。
- **评分与采纳**：`inferbench study scorecard --study <id> --format html --out <file>`、`select-winner`、`finals --confirm`、`s4`、`promote --phase seal|publish|all --winner <ref> --rollback-baseline <ref>`、`rollback --reason <reason>`；HTTP 对等入口为 `inferbench api study-create|study-aggregate|study-validate|study-preflight|study-confirm|study-resume|study-scorecard|study-select-winner|study-finals|study-s4|study-promote|study-rollback` 等 21 个 Study 动作（`X-Actor` + `If-Match` 乐观锁；确认/恢复/重试/晋级带 `Idempotency-Key`）。
- **离线分析交接**：可在本机直接转 `$inferbench-analysis` 分析，或导出 `var/handback/*.tar.gz` 离线原始待分析包副本交由他人独立离线分析、入库与 v2 摘要发布。
- **算力/服务/拓扑离线镜像导出与导入闭环**：导出筛选包/单文件组合包（`fleet-export-preview` / `fleet-export-create`）、统一智能导入（`offline-import`）与双快照对比路由 `$inferbench-observability`；查询离线镜像内关联实验使用 `GET /v1/offline-snapshots/{snapshot_id}/linked-experiments[?service_id=<svc_id>]`（CLI：`inferbench api offline-linked-experiments --snapshot-id <sid> [--service-id <svc_id>]`），该数据物理隔离于生产运行态表。

## 3. 体系级强制红线

1. **先确认后执行**：未获人工显式确认前严禁调用 `confirm` 或 `run-e2e`（携带 `If-Match` + `Idempotency-Key` + `X-Actor`）。确认与中止仅限实验创建人或管理员；个人 Token 操作他人实验返回 `403`，节点管理操作需管理员 Token。
2. **服务器无固定角色**：角色、模型与端口一律以实时 `nodes` / `models` / `topology-global` 为准。
3. **防黑洞等待**：`wait_job` 单次硬上限 `95s`，单回合累计轮询 `<= 100s`。
4. **凭据零明文**：每位使用者配置自己的 `INFERBENCH_TOKEN`；`INFERBENCH_CLUSTER_TOKEN` 仅用于管理员与 Control Plane → Node Agent 服务认证。严禁在命令参数、日志、汇报中出现 Token、SSH 密码或私钥。
5. **写入主权单向流动**：Control Plane 是原始实验事实唯一 SSOT，离线分析与证据仓仅只读导出包并写派生结果。

## 4. 渐进披露参考

- 端到端无 UI 场景剧本与 8 视图 Web UI ↔ Agent CLI 并行对照表：[references/agent-first-playbook.md](references/agent-first-playbook.md)
- 远程 Agent HTTP 接入、个人 Token 与 `/v1/agent/*` 分发契约：[references/remote-agent-api.md](references/remote-agent-api.md)
- 完整架构与 112 工具映射：`docs/architecture/inference-optimization/inferbench-agent-skills.md`
